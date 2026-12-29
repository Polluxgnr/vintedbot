"""Real conversations: the real handlers, engine and database, with a fake Telegram server and a fake Vinted."""

import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest
from telegram import Update
from telegram.request import BaseRequest

import vinted_hunter.bot.app as app_module
from vinted_hunter.ai.cascade import AICascade
from vinted_hunter.ai.llm import LLM
from vinted_hunter.config import ROOT, Settings
from vinted_hunter.db import Database
from vinted_hunter.engine import Hunter
from vinted_hunter.models import Condition, Listing, SearchSpec, Seller
from vinted_hunter.niches import NicheCatalog
from vinted_hunter.runtime import Services
from vinted_hunter.vinted.client import VintedUnavailable

CHAT = 42
NICHES = NicheCatalog.load(ROOT / "config" / "niches.yaml")
SAFE = Seller(id=9, login="claire", rating=4.9, reviews=80)


def item(i, title, price, cond=Condition.VERY_GOOD, seller=SAFE, **kw):
    kw.setdefault("description", title)
    return Listing(id=i, title=title, price=price, condition=cond, seller=seller, url=f"https://www.vinted.fr/items/{i}", **kw)


class FakeVinted:
    """Search pages show title, brand, size, condition and price; the rest needs the item page, as on the real site."""

    circuit_open, cooldown_remaining, requests_made = False, 0, 0
    blocked_since = last_ok = None

    def __init__(self):
        self.shelf: list[Listing] = []
        self.opened: list[int] = []

    def has_budget(self, share=1.0):
        return True

    def block_state(self):
        return {}

    def status_text(self):
        return "Vinted bloque le bot (vérification anti-robot). Prochain essai 14:00"

    def _check(self):
        if self.circuit_open:
            raise VintedUnavailable(self.status_text())

    async def search(self, spec, **kw):
        self._check()
        return [l.model_copy(update={"description": None, "color": None, "category": None, "attrs": {},
                                     "seller": Seller(id=0)}) for l in self.shelf]

    async def enrich(self, listing):
        self._check()
        self.opened.append(listing.id)
        full = next(l for l in self.shelf if l.id == listing.id)
        return full.model_copy(update={"details_loaded": True, "posted_at": datetime.now(timezone.utc)})

    async def seller_wardrobe(self, user_id):
        return []

    async def close(self):
        pass


class FakeTelegram(BaseRequest):
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.fail = False

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    @property
    def read_timeout(self):
        return 5

    async def do_request(self, url, method, request_data=None, **kw):
        name, params = url.rsplit("/", 1)[1], dict(request_data.parameters) if request_data else {}
        if name == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "b", "username": "b"}
        elif name in ("answerCallbackQuery", "deleteMessage", "setMyCommands"):
            result = True
        else:
            if self.fail:
                return 502, b'{"ok":false,"error_code":502,"description":"Bad Gateway"}'
            self.calls.append((name, params))
            result = {"message_id": len(self.calls), "date": 0, "chat": {"id": CHAT, "type": "private"},
                      "text": params.get("text") or params.get("caption") or ""}
        return 200, json.dumps({"ok": True, "result": result}).encode()

    @property
    def texts(self):
        return [re.sub(r"<[^>]+>", "", p.get("text") or p.get("caption") or "") for _, p in self.calls]

    def buttons(self):
        out = {}
        for _, p in self.calls:
            for row in (p.get("reply_markup") or {}).get("inline_keyboard", []):
                out.update({b["text"]: b.get("callback_data") for b in row})
        return out


class Chat:
    def __init__(self, app, tg, vinted, db, hunter, bot):
        self.app, self.tg, self.vinted, self.db, self.hunter, self.bot = app, tg, vinted, db, hunter, bot
        self.n = 0

    async def _send(self, **payload):
        self.n += 1
        await self.app.process_update(Update.de_json({"update_id": self.n, **payload}, self.app.bot))
        for _ in range(1000):                     # searches run as background tasks
            if not asyncio.all_tasks() - {asyncio.current_task()}:
                return
            await asyncio.sleep(0.005)
        raise AssertionError("a background task never ended")

    def _user(self):
        return {"id": CHAT, "is_bot": False, "first_name": "P"}

    async def say(self, text):
        self.tg.calls.clear()
        ent = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}] if text.startswith("/") else []
        await self._send(message={"message_id": 1000 + self.n, "date": 0, "chat": {"id": CHAT, "type": "private"},
                                  "from": self._user(), "text": text, "entities": ent})
        return "\n".join(self.tg.texts)

    async def tap(self, label):
        data = next(d for t, d in self.tg.buttons().items() if label in t)
        self.tg.calls.clear()
        await self._send(callback_query={"id": "1", "from": self._user(), "chat_instance": "x", "data": data,
                                         "message": {"message_id": 5, "date": 1, "text": "x",
                                                     "chat": {"id": CHAT, "type": "private"}}})
        return "\n".join(self.tg.texts)

    async def tap_then_say(self, label, text):
        await self.say("/fils")
        await self.tap(label)
        return await self.say(text)

    async def poll(self):
        """One background pass over the alerts."""
        self.tg.calls.clear()
        for w in await self.db.watches(CHAT, active_only=True):
            await self.hunter.run_watch(w, self.bot.notify)
        return self.tg.texts


@asynccontextmanager
async def open_chat(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, telegram_token="1:x", telegram_allowed_chats=str(CHAT), openrouter_api_key="",
                        db_path=tmp_path / "t.db", pricer_path=tmp_path / "prices.json")
    db, tg, vinted = Database(settings.db_path), FakeTelegram(), FakeVinted()
    await db.connect()
    db.ai_available = False

    async def zero():
        return 0.0

    async def drop(*_):
        return None

    llm = LLM("", spend_today=zero, record_usage=drop)
    hunter = Hunter(settings, db, vinted, AICascade(llm, settings), NICHES)

    class NoTranslation:
        async def translate(self, *_):
            return None

        async def close(self):
            pass

    hunter.translator = NoTranslation()
    monkeypatch.setattr(app_module, "HTTPXRequest", lambda **_: tg)
    bot = app_module.HunterBot(settings)
    app = bot.build()
    bot.sv = Services(settings, db, vinted, llm, hunter, NICHES)
    await app.initialize()
    try:
        yield Chat(app, tg, vinted, db, hunter, bot)
    finally:
        await app.shutdown()
        await db.close()


SWEATER = "alerte pull lacoste bleu marine taille M très bon état moins de 25 €"


async def test_precise_clothing_alert_end_to_end(tmp_path, monkeypatch):
    async with open_chat(tmp_path, monkeypatch) as c:
        out = await c.say(SWEATER)
        assert "Alerte créée" in out and "25 €" in out and "bleu marine" in out and "Taille : M" in out
        c.vinted.shelf = [
            item(1, "Pull Lacoste col V", 18, brand="Lacoste", size="M", color="Marine"),
            item(2, "Pull Lacoste col V", 18, brand="Lacoste", size="M", color="Rouge"),
            item(3, "Pull Lacoste", 18, brand="Lacoste", size="XL", color="Marine"),
            item(4, "Pull Lacoste", 40, brand="Lacoste", size="M", color="Marine"),
            item(5, "Pull Lacoste", 18, Condition.SATISFACTORY, brand="Lacoste", size="M", color="Marine"),
            item(6, "T-shirt Nike", 10, brand="Nike", size="M", color="Marine"),
            item(7, "Maglione Lacoste", 20, brand="Lacoste", size="M"),
        ]
        cards = await c.poll()
        assert len(cards) == 2 and "Marine" in cards[0] and "couleur" in cards[1]      # 7: colour unknown, said so
        assert set(c.vinted.opened) == {1, 2, 7}                                       # the rest cost no request
        assert await c.poll() == []                                                    # never twice
        c.vinted.shelf[0] = c.vinted.shelf[0].model_copy(update={"price": 12})
        assert len(await c.poll()) == 1                                                # except when the price drops


async def test_book_alert_reads_vinted_book_fields(tmp_path, monkeypatch):
    async with open_chat(tmp_path, monkeypatch) as c:
        out = await c.say("alerte livre harry potter et la chambre des secrets moins de 5 €")
        assert "📚 Livre" in out and "5 €" in out
        c.vinted.shelf = [
            item(1, "Harry Potter tome 1", 2, description="Livre", category="Livres et médias Fiction",
                 attrs={"Titre": "Harry Potter et la chambre des secrets", "Auteur": "J. K. Rowling"}),
            item(2, "Harry Potter chambre des secrets", 3, category="Livres et médias Fiction"),
            item(3, "DVD Harry Potter la chambre des secrets", 2),
            item(4, "Harry Potter et la coupe de feu", 3),
            item(5, "Harry Potter chambre des secrets", 9),
        ]
        cards = await c.poll()
        assert len(cards) == 2 and "J. K. Rowling" in "".join(cards)


async def test_isbn(tmp_path, monkeypatch):
    async with open_chat(tmp_path, monkeypatch) as c:
        await c.say("alerte 9782070584642 max 6 euros")
        c.vinted.shelf = [item(1, "Harry Potter", 2, attrs={"ISBN": "9782070584642"}),
                          item(2, "Harry Potter", 2, attrs={"ISBN": "9782070541270"})]
        assert len(await c.poll()) == 1


async def test_listing_already_stored_by_the_harvester_still_alerts(tmp_path, monkeypatch):
    async with open_chat(tmp_path, monkeypatch) as c:
        await c.say("alerte pull lacoste moins de 25 €")
        c.vinted.shelf = [item(1, "Pull Lacoste", 18, brand="Lacoste")]
        await c.db.upsert_listings(c.vinted.shelf)
        assert len(await c.poll()) == 1


async def test_confirm_then_search_then_alert_then_edit(tmp_path, monkeypatch):
    async with open_chat(tmp_path, monkeypatch) as c:
        c.vinted.shelf = [item(1, "Polo Ralph Lauren", 15, brand="Ralph Lauren", size="XL", color="Blanc"),
                          item(2, "Polo Ralph Lauren", 12, brand="Ralph Lauren", size="XL", color="Blanc")]
        assert "J'ai compris" in await c.say("polo ralph lauren blanc XL entre 10 et 20 €")
        out = await c.tap("Chercher maintenant")
        assert "2 annonce(s)" in out and out.index("12 €") < out.index("15 €")
        assert "Alerte créée" in await c.tap("Créer l'alerte")
        assert "Réécris" in await c.tap("Modifier")
        assert "Alerte modifiée" in await c.say("polo ralph lauren noir L moins de 15 €")
        [w] = await c.db.watches(CHAT)
        assert w["spec"].colors == ["noir"] and w["spec"].sizes == ["L"] and w["spec"].price_max == 15
        assert "déjà exactement" in await c.say("alerte polo ralph lauren noir L moins de 15 €")


async def test_blocked_vinted_is_never_reported_as_no_result(tmp_path, monkeypatch):
    async with open_chat(tmp_path, monkeypatch) as c:
        await c.say("pull lacoste moins de 25 €")
        c.vinted.circuit_open = True
        out = await c.tap("Chercher maintenant")
        assert "anti-robot" in out and "pas « aucun résultat »" in out
        assert "anti-robot" in await c.say("/start") and "anti-robot" in await c.say("/watches")


async def test_undelivered_alert_is_sent_later(tmp_path, monkeypatch):
    async def no_wait(_):
        return None
    async with open_chat(tmp_path, monkeypatch) as c:
        await c.say("alerte pull lacoste moins de 25 €")
        c.vinted.shelf = [item(1, "Pull Lacoste", 18, brand="Lacoste")]
        rs = await c.db.runtime_settings(CHAT)
        rs.alerts_paused = True
        await c.db.save_runtime_settings(CHAT, rs)
        assert await c.poll() == []
        rs.alerts_paused = False
        await c.db.save_runtime_settings(CHAT, rs)
        [(chat, deal)] = await c.db.unsent()
        assert await c.bot.notify(chat, deal) and len(c.tg.texts) == 1 and await c.db.unsent() == []


async def test_scammer_is_not_sent(tmp_path, monkeypatch):
    async with open_chat(tmp_path, monkeypatch) as c:
        await c.say("alerte pull lacoste moins de 25 €")
        c.vinted.shelf = [item(1, "Pull Lacoste", 18, brand="Lacoste", description="contacte moi sur whatsapp")]
        assert await c.poll() == []


async def test_wizard_does_not_swallow_the_next_button(tmp_path, monkeypatch):
    async with open_chat(tmp_path, monkeypatch) as c:
        await c.say("/hunt")
        assert "alertes précises" in await c.say("/watches")
        assert "J'ai compris" in await c.say("pull lacoste moins de 25 €")


@pytest.mark.parametrize("command", ["/start", "/niches", "/watches", "/top", "/portfolio", "/stats", "/settings", "/aide", "/fils"])
async def test_every_command_answers(tmp_path, monkeypatch, command):
    async with open_chat(tmp_path, monkeypatch) as c:
        out = await c.say(command)
        assert out and "Erreur" not in out


async def test_bought_from_the_radar_reaches_the_portfolio(tmp_path, monkeypatch):
    async with open_chat(tmp_path, monkeypatch) as c:
        from vinted_hunter.config import RuntimeSettings
        from vinted_hunter.models import Valuation
        from vinted_hunter.scoring import build_deal
        l = item(1, "Switch OLED", 120, model_key="consoles:switch_oled", niche_id="consoles")
        await c.db.save_radar([build_deal(l, Valuation(fair_value=220, confidence=.8), None, RuntimeSettings())])
        c.tg.calls.append(("x", {"reply_markup": {"inline_keyboard": [[{"text": "open", "callback_data": "rv:1"}]]}}))
        await c.tap("open")
        await c.tap("Acheté")
        assert "Switch OLED" in await c.say("/portfolio")


async def test_mute_a_model_from_an_ignored_card(tmp_path, monkeypatch):
    async with open_chat(tmp_path, monkeypatch) as c:
        from vinted_hunter.config import RuntimeSettings
        from vinted_hunter.models import Valuation
        from vinted_hunter.scoring import build_deal
        l = item(1, "Switch OLED", 120, model_key="consoles:switch_oled", model_name="Switch OLED", niche_id="consoles")
        await c.db.save_deal(build_deal(l, Valuation(fair_value=220, confidence=.8), None, RuntimeSettings()), CHAT)
        c.tg.calls.append(("x", {"reply_markup": {"inline_keyboard": [[{"text": "ign", "callback_data": "d:ign:1"}]]}}))
        await c.tap("ign")
        await c.tap("Plus jamais")
        assert await c.db.muted(CHAT) == {"consoles:switch_oled": "Switch OLED"}
        assert "Modèles masqués : Switch OLED" in await c.say("/settings")
        await c.tap("Ne plus rien masquer")
        assert await c.db.muted(CHAT) == {}


async def test_blocked_search_still_gives_the_price_to_aim_for(tmp_path, monkeypatch):
    async with open_chat(tmp_path, monkeypatch) as c:
        await c.db.track([item(i, "Switch OLED", 180 + i, model_key="consoles:switch_oled", niche_id="consoles") for i in range(20)])
        for i in range(20):
            await c.db.update_tracking(i, "sold", 180 + i)
        c.vinted.circuit_open = True
        out = await c.say("switch oled")
        assert "20 ventes suivies" in out and "bonne affaire sous" in out
        target = int(re.search(r"Très bon état : se vend ~\d+ €, bonne affaire sous (\d+)", out).group(1))
        assert 100 < target < 130                                   # 35 % under ~190 €
        assert "20 ventes suivies" in await c.say("/price switch oled")
        assert "pas encore de prix" in await c.say("/price grille-pain rouge")


async def test_feeds_screen_add_and_pause_a_brand(tmp_path, monkeypatch):
    async with open_chat(tmp_path, monkeypatch) as c:
        await c.bot._enable_default_feeds(CHAT)
        out = await c.say("/fils")
        assert "The North Face" in out and "pas encore lu" in out
        await c.tap("Ajouter une marque")
        assert "surveille maintenant Mammut" in await c.say("Mammut")
        assert "déjà surveillée" in await c.tap_then_say("Ajouter une marque", "mammut")
        await c.say("/fils")
        await c.tap("Mammut")
        [w] = [w for w in await c.db.watches(CHAT) if w["name"] == "Mammut"]
        assert not w["active"]


async def test_bargain_outside_the_catalogue_reaches_telegram(tmp_path, monkeypatch):
    from vinted_hunter.pricer import train
    rows = [(f"veste zorblax {x} homme", "Zorblax", p, 2, i % 4 == 0) for i in range(900)
            for x, p in [(("alpine", 200 + i % 9) if i % 2 else ("legere", 60 + i % 5))]]
    async with open_chat(tmp_path, monkeypatch) as c:
        c.hunter.pricer = train(rows)
        await c.db.add_feed(CHAT, "Zorblax", SearchSpec(query="Zorblax", price_min=20), 50)
        others = [item(100 + i, "Veste Zorblax alpine homme", 195 + i, Condition.NEW, brand="Zorblax") for i in range(9)]
        c.vinted.shelf = others
        assert await c.poll() == []                                   # first reading: the backlog
        c.vinted.shelf = [*others,
                          item(1, "Veste Zorblax alpine homme", 90, Condition.NEW, brand="Zorblax"),
                          item(2, "Veste Zorblax legere homme", 40, Condition.NEW, brand="Zorblax")]
        [card] = await c.poll()                                       # the light one is worth 60: not a bargain
        assert "PÉPITE" in card and "90 €" in card and "identiques en ligne" in card
        [feed] = await c.db.watches(CHAT)
        assert feed["polls"] >= 1 and feed["hits"] == 1
