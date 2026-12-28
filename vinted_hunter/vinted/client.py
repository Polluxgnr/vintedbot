"""Async client for Vinted's public JSON API.

Design goals: be a *polite* client - the IP it runs from is the owner's home connection, the same one
they buy from. One shared session, a global minimum interval between requests, a hard hourly request
cap, and on the FIRST 429/403 the client stops (no retry). Pauses: 10 min doubling up to 6 h for a rate limit,
6 h then 24 h for an anti-bot challenge. The pause survives a restart (see block_state/restore_block).
No proxy rotation or anti-bot evasion: if Vinted pushes back, we slow down.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections import deque
from typing import Any

import httpx

from ..models import Listing, SearchSpec
from .parser import PageChanged, item_id_from_url, item_status, parse_catalog_html, parse_item_page

log = logging.getLogger(__name__)

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/141.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
}


MIN_PACE = 30          # requests per hour right after repeated refusals


def _relevant(query: str, listings: list[Listing]) -> bool:
    """At least 1 result in 5 shares a word of the query: otherwise Vinted answered something else."""
    words = {w for w in re.findall(r"[a-z0-9]{3,}", query.lower())}
    if not words:
        return True
    hits = sum(1 for l in listings if words & set(re.findall(r"[a-z0-9]{3,}", f"{l.title} {l.brand or ''}".lower())))
    return hits >= len(listings) / 5


class VintedUnavailable(RuntimeError):
    """Raised while the circuit breaker is open."""


class VintedClient:
    def __init__(self, domain: str = "www.vinted.fr", min_interval: float = 2.0, timeout: float = 20.0,
                 max_per_hour: int = 360):
        self.domain = domain
        self.base = f"https://{domain}"
        self.min_interval = min_interval
        self._http = httpx.AsyncClient(headers=_HEADERS, timeout=timeout, follow_redirects=True)
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self._session_ready = False
        self._failures = 0
        self._open_until = 0.0
        self.requests_made = 0
        self.cap = max_per_hour                   # never above this
        self.max_per_hour = max_per_hour          # current pace: halved by a refusal, back up slowly while all is well
        self._pace_at = time.monotonic()
        self._window: deque[float] = deque()      # request timestamps of the last hour
        self._strikes = 0                         # consecutive 429/403 blocks (decay after 6 h clean)
        self._last_block = 0.0
        self.blocked_since: float | None = None   # wall clock; None = Vinted answers normally
        self.block_reason: str | None = None
        self.last_ok: float | None = None         # wall clock of the last page read

    async def close(self) -> None:
        await self._http.aclose()

    @property
    def circuit_open(self) -> bool:
        return time.monotonic() < self._open_until

    @property
    def cooldown_remaining(self) -> int:
        return max(0, int(self._open_until - time.monotonic()))

    @property
    def requests_last_hour(self) -> int:
        cutoff = time.monotonic() - 3600
        while self._window and self._window[0] < cutoff:
            self._window.popleft()
        return len(self._window)

    def has_budget(self, share: float = 1.0) -> bool:
        """Background work (harvester) only runs below `share` of the hourly cap, so searches always have room."""
        return not self.circuit_open and self.requests_last_hour < self.max_per_hour * share

    # ------------------------------------------------------------------ core
    async def _bootstrap(self) -> None:
        """Visiting the homepage gives the anonymous session cookie the API expects."""
        self._http.cookies.clear()
        await self._throttle()
        resp = await self._http.get(self.base + "/", headers={"Accept": "text/html"})
        log.info("Vinted session bootstrap: HTTP %s", resp.status_code)
        if resp.status_code in (403, 429):
            self._block(resp, "/")                # the homepage refusal is a block: don't send another request
        self._session_ready = resp.status_code < 400

    def _block(self, resp: httpx.Response, path: str) -> None:
        """Vinted refuses: stop everything at once. Insisting is exactly what gets an address banned."""
        challenge = resp.headers.get("cf-mitigated") == "challenge" or resp.status_code == 403
        self._strikes += 1
        self.max_per_hour, self._pace_at = max(MIN_PACE, self.max_per_hour // 2), time.monotonic()
        pause = (6 * 3600 if self._strikes == 1 else 24 * 3600) if challenge \
            else min(6 * 3600, 600 * 2 ** (self._strikes - 1))
        self.pause(pause, "vérification anti-robot" if challenge else "trop de requêtes")
        log.warning("Vinted HTTP %s on %s: pausing all requests %ss (block #%s)",
                    resp.status_code, path, pause, self._strikes)
        raise VintedUnavailable(self.status_text())

    def pause(self, seconds: float, reason: str) -> None:
        self._last_block = time.monotonic()
        self._open_until = time.monotonic() + seconds
        self._session_ready = False
        self.block_reason = reason
        self.blocked_since = self.blocked_since or time.time()

    def status_text(self) -> str:
        """What the user must read when Vinted can't be reached."""
        if not self.circuit_open:
            return "Vinted répond normalement"
        at = time.localtime(time.time() + self.cooldown_remaining)
        day = "" if at.tm_yday == time.localtime().tm_yday else "demain " if self.cooldown_remaining < 86400 else "le %d/%m "
        return f"Vinted bloque le bot ({self.block_reason}). Prochain essai {time.strftime(day + '%H:%M', at)}"

    def block_state(self) -> dict:
        return {"until": time.time() + self.cooldown_remaining if self.circuit_open else 0, "strikes": self._strikes,
                "since": self.blocked_since, "reason": self.block_reason, "last_ok": self.last_ok, "pace": self.max_per_hour}

    def restore_block(self, state: dict) -> None:
        """A restart must not send a request Vinted just refused."""
        self._strikes = int(state.get("strikes") or 0)
        self.last_ok, self.blocked_since = state.get("last_ok"), state.get("since")
        self.block_reason = state.get("reason")
        self.max_per_hour = min(self.cap, int(state.get("pace") or self.cap))
        if (left := (state.get("until") or 0) - time.time()) > 0:
            self._last_block = time.monotonic()
            self._open_until = time.monotonic() + left

    async def _throttle(self) -> None:
        async with self._lock:
            if self.requests_last_hour >= self.max_per_hour:      # never sleep on the cap while holding the lock
                minutes = max(1, round((self._window[0] + 3600 - time.monotonic()) / 60))
                raise VintedUnavailable(f"Plafond de {self.max_per_hour} requêtes/heure atteint, réessaie dans {minutes} min")
            wait = self._last_request + self.min_interval * random.uniform(1.0, 1.4) - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            if self.circuit_open:                 # blocked while this request was queued
                raise VintedUnavailable(self.status_text())
            self._last_request = time.monotonic()
            self._window.append(self._last_request)
            self.requests_made += 1

    async def _get(self, path: str, params: Any = None, *, as_json: bool = True, retries: int = 3) -> Any:
        if self.circuit_open:
            raise VintedUnavailable(self.status_text())
        if not self._session_ready:
            try:
                await self._bootstrap()
            except httpx.TransportError as exc:          # no network / DNS down: a pause, not a crash
                raise VintedUnavailable(f"Vinted injoignable (réseau : {type(exc).__name__})") from exc

        for attempt in range(retries):
            await self._throttle()
            try:
                headers = None if as_json else {"Accept": "text/html,application/xhtml+xml"}
                resp = await self._http.get(self.base + path, params=params, headers=headers)
            except httpx.TransportError as exc:
                log.warning("Vinted transport error on %s: %s %s", path, type(exc).__name__, exc)
                await asyncio.sleep(2 ** attempt)
                continue

            if resp.status_code == 401:            # session expired
                await self._bootstrap()
                continue
            if resp.status_code == 404:
                return None
            if resp.status_code in (403, 429):
                self._block(resp, path)
            if resp.status_code >= 500:
                self._failures += 1
                backoff = min(600, 15 * 2 ** self._failures)
                log.warning("Vinted HTTP %s on %s, backing off %ss", resp.status_code, path, backoff)
                if self._failures >= 3:
                    self.pause(backoff, "panne de Vinted")
                    raise VintedUnavailable(self.status_text())
                await asyncio.sleep(min(backoff, 30))
                continue

            resp.raise_for_status()
            self._failures = 0
            if self._strikes and time.monotonic() - self._last_block > 6 * 3600:
                self._strikes = 0
            if self.max_per_hour < self.cap and time.monotonic() - self._pace_at > 3600:
                self.max_per_hour = min(self.cap, self.max_per_hour + 10)
                self._pace_at = time.monotonic()
            self.blocked_since = self.block_reason = None
            self.last_ok = time.time()
            return resp.json() if as_json else resp.text
        # Retries exhausted (network): never return None here, callers read None as "404 / item gone".
        raise VintedUnavailable("Vinted injoignable (réseau)")

    # ------------------------------------------------------------- endpoints
    # Vinted retired the public /api/v2/catalog/items JSON endpoint (404) and the
    # item/user JSON endpoints answer 403 to anonymous clients, so we read the same
    # server-rendered HTML pages a browser gets.
    async def search(self, spec: SearchSpec, *, page: int = 1, per_page: int = 96,
                     order: str = "newest_first") -> list[Listing]:
        """One catalog page (~46 listings). `per_page` is kept for API compatibility."""
        cheapest_first = order == "price_low_to_high" and bool(spec.query)
        if cheapest_first:
            # Vinted ignores search_text when sorting by ascending price (it returns random 1 € items from the
            # whole catalog). Ask for the relevant listings and sort them ourselves.
            order = "relevance"
        params: list[tuple[str, Any]] = [("search_text", spec.query), ("order", order)]
        if page > 1:
            params.append(("page", page))
        params += [("catalog[]", c) for c in spec.catalog_ids]
        params += [("brand_ids[]", b) for b in spec.brand_ids]
        params += [("status_ids[]", int(c)) for c in spec.conditions]
        if spec.price_min:
            params.append(("price_from", spec.price_min))
        if spec.price_max:
            params.append(("price_to", spec.price_max))
        if spec.price_min or spec.price_max:
            params.append(("currency", "EUR"))
        page_html = await self._get("/catalog", params, as_json=False)
        try:
            listings = parse_catalog_html(page_html, self.domain) if page_html else []
        except PageChanged as exc:
            # It happened on 26 Nov: a redesign made every search look empty for a month, without a single error.
            self.pause(6 * 3600, "la page de recherche a changé de format, le bot doit être mis à jour")
            log.error("Vinted search page no longer readable: parser update needed")
            raise VintedUnavailable(self.status_text()) from exc
        if spec.query and len(listings) >= 10 and not _relevant(spec.query, listings):
            log.warning("Vinted ignored the search text %r (order=%s): results discarded", spec.query, order)
            return []
        return sorted(listings, key=lambda l: l.price) if cheapest_first else listings

    async def enrich(self, listing: Listing) -> Listing:
        """Load full description, every photo and the seller's rating from the item page."""
        try:
            page = await self._get(f"/items/{listing.id}", as_json=False)
            if page:
                return parse_item_page(page, listing, self.domain) or listing
        except httpx.HTTPError as exc:
            log.debug("Could not enrich %s: %s", listing.id, exc)
        return listing

    async def seller_wardrobe(self, user_id: int) -> list[Listing]:
        """The seller's other listings (first page of their profile)."""
        page = await self._get(f"/member/{user_id}", as_json=False)
        return parse_catalog_html(page, self.domain) if page else []

    async def item_status(self, item_id: int) -> tuple[str, float | None]:
        """Status for the sales database: active | reserved | sold | gone (404 = deleted or sold)."""
        page = await self._get(f"/items/{item_id}", as_json=False)
        if page is None:
            return "gone", None
        try:
            return item_status(page)
        except PageChanged as exc:
            raise VintedUnavailable("Fiche Vinted illisible") from exc

    async def listing_from_url(self, url: str) -> Listing | None:
        """Build a listing from a bare URL (used by /analyze)."""
        item_id = item_id_from_url(url)
        if not item_id:
            return None
        page = await self._get(f"/items/{item_id}", as_json=False)
        return parse_item_page(page, None, self.domain, item_id) if page else None
