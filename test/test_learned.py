"""Learned prices, feeds, and the background loop that chooses what to read."""

import random

import pytest

from test_core import CATALOG, make
from vinted_hunter import feeds
from vinted_hunter.config import RuntimeSettings
from vinted_hunter.db import Database
from vinted_hunter.engine import Hunter
from vinted_hunter.models import Condition, SearchSpec, Valuation
from vinted_hunter.pricer import Pricer, train
from vinted_hunter.scoring import build_deal, gate_fails


@pytest.fixture(scope="module")
def pricer():
    """An invented brand: coats sell 200 €, hats 20 €; asking prices are inflated, sales are not."""
    rnd = random.Random(1)
    rows = []
    for i in range(1500):
        kind, base = rnd.choice([("manteau", 200), ("bonnet", 20)])
        extra = rnd.choice(["noir", "bleu", "taille", "hiver", "laine"])
        sold = i % 5 == 0
        rows.append((f"{kind} zorblax {extra}", "Zorblax", base * rnd.uniform(0.95, 1.05) / (1 if sold else 0.88), 2, sold))
    rows += [(f"objet {rnd.choice('abcdef')}{rnd.choice('abcdef')} divers", "Divers", rnd.choice([5, 50, 500]), 2, False) for _ in range(800)]
    return train(rows)


def test_learns_what_words_are_worth(pricer):
    coat, hat = pricer.estimate("Manteau Zorblax noir", "Zorblax"), pricer.estimate("bonnet zorblax bleu", "Zorblax")
    assert 180 < coat.value < 220 and 17 < hat.value < 24
    assert coat.known and coat.dist == sorted(coat.dist)
    vague = pricer.estimate("objet divers", "Divers")
    assert not vague.known and pricer.estimate("inconnu total", "Rien") is None


def test_model_survives_a_save(pricer, tmp_path):
    pricer.save(tmp_path / "p.json")
    again = Pricer.load(tmp_path / "p.json")
    assert again.estimate("Manteau Zorblax", "Zorblax").value == pytest.approx(pricer.estimate("Manteau Zorblax", "Zorblax").value, rel=0.01)
    assert Pricer.load(tmp_path / "missing.json") is None


def test_product_outside_the_catalogue_gets_a_value(pricer):
    h = Hunter.__new__(Hunter)
    h.pricer = pricer
    v = h._with_learned(make("manteau zorblax noir", 60, Condition.NEW, brand="Zorblax"), Valuation(), False)
    assert v.learned and 190 < v.fair_value < 240 and v.confidence > 0.6
    assert h._with_learned(make("objet divers", 60, brand="Divers"), Valuation(), False).fair_value is None      # silent


def test_disagreement_blocks_the_purchase():
    v = Valuation(fair_value=150, safe_value=75, low=70, high=200, confidence=0.9, learned=True)
    d = build_deal(make("Switch OLED", 70, details_loaded=True), v, CATALOG.get("consoles"), RuntimeSettings())
    assert any("pas d'accord" in f for f in gate_fails(d, CATALOG.get("consoles"), RuntimeSettings()))


async def _hunter(tmp_path, *specs):
    db = Database(tmp_path / "t.db")
    await db.connect()
    for name, score, polls, last in specs:
        wid = await db.add_feed(1, name, SearchSpec(query=name), score)
        await db.conn.execute("UPDATE watches SET polls=?, last_run=? WHERE id=?", (polls, last, wid))
    h = Hunter.__new__(Hunter)
    h.db, h._last_run = db, {}
    h.s = type("S", (), {"watch_interval_s": 300})()
    return h, db


async def test_requests_go_to_what_pays_after_the_users_alerts(tmp_path):
    h, db = await _hunter(tmp_path, ("pays", 80, 50, None), ("dead", 0, 50, None), ("new", 0, 0, None))
    try:
        assert [w["name"] for w in await h._due()] == ["pays"]
        await db.add_watch(1, "custom", "mine", SearchSpec(query="pull lacoste", price_max=25))
        assert [w["name"] for w in await h._due()] == ["mine", "pays"]
        await db.touch_watch(1, 0)                       # just read: the others get their turn, the unknown one first
        assert [w["name"] for w in await h._due()] == ["mine", "new"]
    finally:
        await db.close()


def test_a_feed_that_never_pays_fades():
    score = 50.0
    for _ in range(40):
        score = feeds.new_score(score, 0)
    assert score < 1


async def test_old_niches_become_feeds_once(tmp_path):
    db = Database(tmp_path / "t.db")
    await db.connect()
    try:
        await db.add_watch(7, "niche", "Sneakers", SearchSpec(niche_id="sneakers"))
        await db.add_watch(7, "custom", "mine", SearchSpec(query="x"))
        for _ in range(2):
            await db.replace_niches(feeds.defaults())
        kinds = [w["kind"] for w in await db.watches(7)]
        assert "niche" not in kinds and kinds.count("custom") == 1 and kinds.count("feed") == len(feeds.defaults())
    finally:
        await db.close()


async def test_sale_reaches_the_training_set(tmp_path):
    db = Database(tmp_path / "t.db")
    await db.connect()
    try:
        l = make("Switch OLED", 200, model_key="consoles:switch_oled", niche_id="consoles")
        await db.upsert_listings([l])
        await db.track([l])
        await db.update_tracking(l.id, "sold", 180)
        assert await db.price_book() == [("Switch OLED", None, 180.0, 2, True)]
    finally:
        await db.close()


def test_brand_is_deduced_from_a_question(pricer):
    assert pricer.guess_brand("manteau hiver") == "zorblax" and pricer.guess_brand("qwerty") is None
    guessed = pricer.estimate("manteau hiver", pricer.guess_brand("manteau hiver"))
    assert abs(guessed.value - 200) < abs(pricer.estimate("manteau hiver", None).value - 200)      # closer to the truth
