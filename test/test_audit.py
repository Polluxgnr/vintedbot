"""One regression test per failure found in the December audit."""

import httpx
import pytest

from test_core import CATALOG, make
from vinted_hunter.ai.llm import LLM
from vinted_hunter.config import RuntimeSettings
from vinted_hunter.criteria import apply_to_spec, mismatch, parse_request, unknowns
from vinted_hunter.engine import Hunter
from vinted_hunter.market import chance_above, estimate
from vinted_hunter.models import Condition, SearchSpec, Valuation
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
    ("chaussures new balance 990 taille 42,5 1 500 euros max", "new balance 990", 1500, ["42.5"]),
    ("polo lacoste M 9,50€", "polo lacoste", 9.5, ["M"]),
    ("super nintendo", "super nintendo", None, []),
    ("thinkpad t14 budget 300", "thinkpad t14", 300, []),
    ("carte graphique rtx 3070", "carte graphique rtx 3070", None, []),
    ("je voudrais une veste north face noire en L pas plus de 60 balles", "veste north face", 60, ["L"]),
    ("t'as pas des nike dunk low 43 à moins de 70€", "nike dunk low", 70, ["43"]),
    ("un jean levis 501 noir w31 l32 bon état 25 max", "jean levis 501", 25, ["W31", "L32"]),
    ("baskets adidas samba og blanches 41 1/3 60€", "adidas samba og", 60, ["41"]),
    ("appareil photo argentique canon ae-1 moins de 100€", "canon ae 1", 100, []),
    ("costume bleu marine 48 homme", "costume", None, ["48"]),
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
    assert again.max_per_hour == 180 and again.cap == 360          # half the pace after a refusal, remembered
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


def test_details_sellers_omit_are_flagged_not_required():
    s = _spec("pull uniqlo homme laine mérinos gris taille S moins de 20 €")
    l = make("Pull Uniqlo gris", 12, size="S", details_loaded=True, category="Hommes Pulls")
    assert mismatch(l, s) is None and unknowns(l, s) == ["laine", "merinos"]
    assert "rayon femme" in mismatch(l.model_copy(update={"category": "Femmes Pulls"}), s)


def test_pocket_book_without_the_word_book():
    s = _spec("stephen king ça poche 4 €")
    assert s.kind == "book" and s.price_max == 4 and s.labels == ["poche"]


def test_value_follows_real_sales_not_the_seed():
    """Moncler jackets: seeded at 550 €, really sold around 150 €."""
    sold = [(p, Condition.VERY_GOOD) for p in (135, 140, 145, 148, 150, 152, 155, 160, 163, 165, 170, 175)]
    v = estimate(Condition.VERY_GOOD, reference=550, comps=[(220, Condition.VERY_GOOD)] * 30, sold=sold)
    assert 150 < v.fair_value < 215 and chance_above(v.dist, 130) > 0.9 and chance_above(v.dist, 172) < 0.2


def test_unprofitable_history_blocks_the_pepite():
    from vinted_hunter.scoring import build_deal, gate_fails
    v = Valuation(fair_value=200, low=100, high=300, confidence=0.9, dist=[60 + 10 * i for i in range(19)], dist_n=40)
    d = build_deal(make("Switch OLED", 110, details_loaded=True), v, CATALOG.get("consoles"), RuntimeSettings())
    assert d.valuation.resale_chance < 0.8
    assert any("ventes passées" in f for f in gate_fails(d, CATALOG.get("consoles"), RuntimeSettings()))


def test_crowded_price_is_not_a_bargain():
    from vinted_hunter.scoring import build_deal, gate_fails
    v = Valuation(fair_value=121, low=100, high=140, confidence=0.9, crowd=0.3)
    d = build_deal(make("New Balance 9060", 45, Condition.NEW, details_loaded=True), v, CATALOG.get("sneakers"), RuntimeSettings())
    assert any("contrefaçons" in f for f in gate_fails(d, CATALOG.get("sneakers"), RuntimeSettings()))


@pytest.mark.parametrize("title,ok", [("MacBook Pro M1 écran à remplacer", False), ("iPhone 15 pro Lock", False),
                                      ("MacBook Pro M1 comme neuf", True)])
def test_repair_and_locked(title, ok):
    from vinted_hunter.inspection import inspect_listing
    assert (not [f for f in inspect_listing(make(title, 300), None).defects if f.impact >= 0.3]) is ok


@pytest.mark.parametrize("niche,title,known", [
    ("apple_tech", "Airpod pro 2 sinistra", False), ("retro_gaming", "One Piece Unlimited Cruise SP 2 3DS", False),
    ("retro_gaming", "Nintendo 3DS Azul", True), ("outdoor_premium", "Arc'teryx Beta pants Gore-tex", False),
])
def test_unseen_sample_intruders(niche, title, known):
    m = CATALOG.get(niche).identify(title, None, 90)
    assert bool(m and not m.generic) is known
