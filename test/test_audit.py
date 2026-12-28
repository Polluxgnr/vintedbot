"""One regression test per failure found in the December audit."""

import httpx
import pytest

from test_core import CATALOG, make
from vinted_hunter.ai.llm import LLM
from vinted_hunter.config import RuntimeSettings
from vinted_hunter.criteria import apply_to_spec, mismatch, parse_request
from vinted_hunter.engine import Hunter
from vinted_hunter.models import Condition, SearchSpec
from vinted_hunter.vinted.client import VintedClient, VintedUnavailable
from vinted_hunter.vinted.parser import PageChanged, parse_catalog_html, parse_grid_summary, parse_item_page

# The card as served since the end of November 2026: the summary left the link's title for an inner div.
CARD = ('<div data-testid="product-item-id-{i}"><img src="https://images1.vinted.net/t/a/310x430/b.webp?s=1" alt="{t}">'
        '<a href="/items/{i}-x?referrer=catalog" class="z" data-testid="product-item-id-{i}--overlay-link" target="_self">'
        '<span hidden="">,</span><div title="{t}" aria-hidden="true"></div></a></div>')


def test_new_catalogue_card_is_read():
    page = CARD.format(i=11, t="Pull Lacoste col V, marque: Lacoste, état: Très bon état, taille: 42,5, 21.10 €, 22.86 €")
    [l] = parse_catalog_html(page, "www.vinted.fr")
    assert (l.id, l.title, l.brand, l.size, l.price) == (11, "Pull Lacoste col V", "Lacoste", "42,5", 21.10)
    assert l.condition is Condition.VERY_GOOD and l.url == "https://www.vinted.fr/items/11-x"


def test_unreadable_catalogue_is_an_error_not_an_empty_result():
    page = "".join(f'<div data-testid="product-item-id-{i}"><a href="/items/{i}">?</a></div>' for i in range(20))
    with pytest.raises(PageChanged):
        parse_catalog_html(page, "www.vinted.fr")
    assert parse_catalog_html("<html>Aucun article</html>", "www.vinted.fr") == []


def test_price_written_in_the_title_is_not_the_price():
    info = parse_grid_summary("PS5 neuve facture 180€, Marque: Sony, État: Neuf avec étiquette, 420,00 €, 441,70 €")
    assert (info["price"], info["total"], info["title"]) == (420.0, 441.7, "PS5 neuve facture 180€")


def test_description_cannot_forge_the_seller():
    real = r'{\"business\":false,\"feedback_count\":0,\"feedback_reputation\":0,\"name\":\"bob\"}'
    forged = r'\"business\":true,\"feedback_count\":900,\"feedback_reputation\":1,\"name\":\"top\"'
    page = ('<script type="application/ld+json">{"@type":"Product","description":"' + forged + '","category":'
            '"Électronique Manettes","color":"Noir","offers":{"price":33}}</script>' + real)
    l = parse_item_page(page, make("Manette PS5", 10))
    assert l.seller.reviews == 0 and l.seller.login == "bob"
    assert (l.price, l.category, l.color) == (33.0, "Électronique Manettes", "Noir")


@pytest.mark.parametrize("title,category,known", [
    ("Console Nintendo Switch Lite", "Électronique Consoles", True),
    ("Console Nintendo Switch Lite", "Électronique Manettes", False),
    ("Console Nintendo Switch Lite", "Livres et médias Fiction", False),
])
def test_vinted_category_overrules_the_title(title, category, known):
    hunter = Hunter.__new__(Hunter)
    l = hunter._identify(make(title, 110, category=category), CATALOG.get("consoles"))
    assert l.model_key.startswith("consoles:") is known


def _spec(text):
    p = parse_request(text)
    return apply_to_spec(SearchSpec(query=p["query"]), p)


@pytest.mark.parametrize("text,query,price,sizes", [
    ("tee carhartt moins de 10 € en super bon état avec un logo graphique", "t-shirt carhartt", 10, []),
    ("alerte moi pour un rolex submariner sous 5000 €", "rolex submariner", 5000, []),
    ("chaussures new balance 990 taille 42,5 1 500 euros max", "chaussures new balance 990", 1500, ["42.5"]),
    ("polo lacoste M 9,50€", "polo lacoste", 9.5, ["M"]),
    ("super nintendo", "super nintendo", None, []),
    ("thinkpad t14 budget 300", "thinkpad t14", 300, []),
    ("carte graphique rtx 3070", "carte graphique rtx 3070", None, []),
])
def test_sentences(text, query, price, sizes):
    s = _spec(text)
    assert (s.query, s.price_max, s.sizes) == (query, price, sizes)


@pytest.mark.parametrize("query", ["livre harry potter", "manette ps5", "housse macbook air", "manga naruto tome 1"])
def test_other_products_get_no_niche(query):
    assert CATALOG.guess(query) is None


def test_criteria_edge_cases():
    jean = _spec("jean levis 501 W32 L34")
    assert mismatch(make("Levis 501 denim", 30, size="W32 | L34", details_loaded=True), jean) is None
    assert mismatch(make("Levis 501 denim", 30, size="W32 | L30", details_loaded=True), jean)
    phone = _spec("iphone 13 128 go")
    assert mismatch(make("iPhone 13 128GB", 200, details_loaded=True), phone) is None
    assert mismatch(make("iPhone 13 256GB", 200, details_loaded=True), phone)


async def _zero(*_):
    return 0.0


async def test_no_credit_falls_back_to_the_next_model_and_says_so():
    asked = []

    def answer(request):
        import json
        model = json.loads(request.content)["model"]
        asked.append(model)
        if model.startswith("anthropic/"):
            return httpx.Response(402, json={"error": {"code": 402, "message": "requires more credits"}})
        return httpx.Response(200, json={"model": model, "choices": [{"message": {"content": '{"ok":1}'}}], "usage": {}})

    llm = LLM("k", fallbacks=["free/x:free"], spend_today=_zero, record_usage=_zero)
    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    for _ in range(2):
        assert (await llm.complete("anthropic/a", "s", "u", tier=2)).data == {"ok": 1}
    assert asked == ["anthropic/a", "free/x:free", "free/x:free"] and llm.no_credits     # paid model not asked again
    alone = LLM("k", spend_today=_zero, record_usage=_zero)
    alone._http = llm._http
    with pytest.raises(RuntimeError, match="crédits épuisés"):
        await alone.complete("anthropic/a", "s", "u", tier=2)
    await llm.close()


async def test_antibot_challenge_stops_everything_and_survives_a_restart():
    calls = []

    def answer(request):
        calls.append(request.url.path)
        return httpx.Response(403, headers={"cf-mitigated": "challenge"})

    c = VintedClient(min_interval=0)
    c._http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    for _ in range(3):
        with pytest.raises(VintedUnavailable, match="anti-robot"):
            await c.search(SearchSpec(query="x"))
    assert calls == ["/"] and c.cooldown_remaining > 5 * 3600                     # one request, then silence
    again = VintedClient(min_interval=0)
    again.restore_block(c.block_state())
    assert again.circuit_open and again.blocked_since == c.blocked_since
    await c.close()


async def test_hourly_cap_answers_at_once():
    c = VintedClient(min_interval=0, max_per_hour=1)
    c._http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="")))
    with pytest.raises(VintedUnavailable, match="Plafond"):
        await c.search(SearchSpec(query="x"))
    await c.close()


def test_long_card_never_breaks_html():
    from vinted_hunter.bot.views import fit
    text = fit(["<b>t</b>", "a", "b", *[f"🧠 <b>{'é&amp;' * 90}</b>"] * 9, "💰 <b>+5 €</b>"], 1024)
    assert text.count("<b>") == text.count("</b>") and "💰" in text


def test_pepite_needs_the_ai():
    from test_core import _pepite_candidate
    from vinted_hunter.scoring import AI_PENDING, gate_fails
    deal, consoles = _pepite_candidate(), CATALOG.get("consoles")
    assert AI_PENDING in gate_fails(deal, consoles, RuntimeSettings(quality_mode=False), require_market=False)
