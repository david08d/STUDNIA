import asyncio
from types import SimpleNamespace

import pytest
import bot
import picks
import reports


@pytest.fixture
def db(tmp_path):
    return tmp_path / "t.db"


def item(article, model, size, qty=1, buy="2000", supplier="S1"):
    return {"article": article, "model": model, "size": size, "qty": qty, "buy": buy, "supplier": supplier}


STOCK = [
    item("A-1", "Nike Pegasus Trail GTX", "42", buy="2500"), item("A-1", "Nike Pegasus Trail GTX", "43", buy="2500"),
    item("B-2", "Adidas Superstar", "42", buy="1800"), item("B-2", "Adidas Superstar", "44", buy="1800"),
    item("C-3", "Nike Air Force", "41", buy="3200"), item("D-4", "Nike Zoom", "42", qty=0),
    item("E-5", "New Balance 574", "42", buy="2100"),
]


# ---------------------------------------------------------------- розбір запиту

def test_parse_full_request():
    r = picks.parse_request("клієнту розмір 42, на зиму, водонепроникні, Nike, до 3000")
    assert r["sizes"] == ["42"] and r["seasons"] == ["winter"] and r["features"] == ["waterproof"]
    assert r["keywords"] == ["nike"] and r["max_buy"] == 3000


def test_parse_size_range_half_sizes_and_k_budget():
    r = picks.parse_request("42-44 і 45,5 жіночі літні до 3к")
    assert r["sizes"] == ["42", "43", "44", "45.5"] and r["gender"] == "women"
    assert r["seasons"] == ["summer"] and r["max_buy"] == 3000


def test_budget_number_is_not_taken_as_size():
    assert picks.parse_request("до 40к зима")["sizes"] == [] and picks.parse_request("до 40к зима")["max_buy"] == 40000


def test_parse_demi_and_insulated_and_article_keyword():
    r = picks.parse_request("осінь утеплені dh5128-001")
    assert r["seasons"] == ["demi"] and r["features"] == ["insulated"] and r["keywords"] == ["dh5128-001"]


# ---------------------------------------------------------------- підбір

def attrs_loader_factory(table):
    def loader(groups):
        return {k: v for k, v in table.items() if k in groups}, "", 0
    return loader


WINTER_WP = {"season": ["winter"], "waterproof": True, "insulated": False, "gender": "men", "confidence": "high"}
SUMMER = {"season": ["summer"], "waterproof": False, "insulated": False, "gender": "unisex", "confidence": "high"}


def test_filters_by_size_stock_and_budget():
    res = picks.build_report(STOCK, picks.parse_request("розмір 42 до 2200"), market=lambda a: None)
    assert [r["article"] for r in res["rows"]] == ["B-2", "E-5"]       # A-1 дорогий, D-4 немає, C-3 без 42
    assert res["total"] == 4                                   # D-4 без наявності не рахується


def test_season_and_waterproof_use_attrs_and_reject_mismatch():
    loader = attrs_loader_factory({"a1": WINTER_WP, "b2": SUMMER})
    res = picks.build_report(STOCK, picks.parse_request("42 зима водонепроникні"), attrs_loader=loader, market=lambda a: None)
    by = {r["article"]: r for r in res["rows"]}
    assert "A-1" in by and by["A-1"]["unknown"] == []
    assert "B-2" not in by                                              # літня
    assert by["E-5"]["unknown"] == ["сезон", "водонепроникність"]       # невідомо, але не викинуто


def test_unknown_models_rank_after_confirmed_ones():
    loader = attrs_loader_factory({"a1": WINTER_WP})
    res = picks.build_report(STOCK, picks.parse_request("42 зима"), attrs_loader=loader, market=lambda a: None)
    assert res["rows"][0]["article"] == "A-1"


def test_margin_ranking_uses_market_median():
    prices = {"B-2": 3000.0, "E-5": 2400.0}
    res = picks.build_report(STOCK, picks.parse_request("розмір 42 adidas"), market=lambda a: prices.get(a))
    assert [r["article"] for r in res["rows"]] == ["B-2"]
    assert res["rows"][0]["margin"] == 1200 and res["rows"][0]["margin_pct"] == 67


def test_expensive_ai_is_asked_only_after_cheap_filters():
    asked = []

    def loader(groups):
        asked.extend(groups)
        return {}, "", 0
    picks.build_report(STOCK, picks.parse_request("розмір 44 зима"), attrs_loader=loader, market=lambda a: None)
    assert asked == ["b2"]                  # лише модель, яка має розмір 44


# ---------------------------------------------------------------- кеш характеристик (економія токенів)

def test_gemini_is_asked_once_per_model_then_cached(db):
    calls = []

    def ask(batch):
        calls.append([g["article"] for g in batch])
        return {picks._na(g["article"]): dict(WINTER_WP, source="ai") for g in batch}
    groups = picks.group_stock(STOCK)
    a1, _, n1 = picks.load_attrs(groups, ask=ask, ads_lookup=lambda a: None, path=db)
    a2, _, n2 = picks.load_attrs(groups, ask=ask, ads_lookup=lambda a: None, path=db)
    assert n1 == 4 and n2 == 0 and len(calls) == 1 and a1.keys() == a2.keys()


def test_ads_cache_is_used_before_paying_gemini(db):
    def ask(batch):
        raise AssertionError("не повинно йти до Gemini")
    entry = {"season": "демісезон / всесезон", "membrane": "Є (Gore-Tex)", "type_gender": "Кросівки жіночі"}
    lookup = lambda a: picks.attrs_from_ads_cache(entry)
    attrs, err, asked = picks.load_attrs(picks.group_stock(STOCK), ask=ask, ads_lookup=lookup, path=db)
    assert asked == 0 and attrs["a1"]["waterproof"] is True and attrs["a1"]["gender"] == "women"
    assert set(attrs["a1"]["season"]) == {"demi", "all"}


def test_gemini_failure_does_not_break_report(db):
    def ask(batch):
        raise RuntimeError("429 ліміт")
    attrs, err, asked = picks.load_attrs(picks.group_stock(STOCK), ask=ask, ads_lookup=lambda a: None, path=db)
    assert attrs == {} and "429" in err and asked == 0


def test_max_new_limits_paid_requests(db):
    calls = []

    def ask(batch):
        calls.append(len(batch))
        return {}
    picks.load_attrs(picks.group_stock(STOCK), ask=ask, ads_lookup=lambda a: None, path=db, max_new=3)
    assert sum(calls) == 3


def test_validate_attrs_rejects_garbage():
    assert picks.validate_attrs({"season": ["monsoon"]}) is None
    assert picks.validate_attrs("x") is None
    ok = picks.validate_attrs({"season": ["winter"], "waterproof": True, "gender": "men", "confidence": "high"})
    assert ok["waterproof"] is True and ok["insulated"] is None


# ---------------------------------------------------------------- збережені звіти і публікація

def test_report_roundtrip_and_reuse(db):
    rows = [{"article": "A-1", "model": "Nike", "sizes": ["42"]}, {"article": "B-2", "model": "Adidas", "sizes": ["44"]}]
    rid = reports.save_report("pick", "зима 42", "Розмір 42, Зима!", rows, {"request": {"sizes": ["42"]}}, path=db)
    rep = reports.get_report(rid, path=db)
    assert [r["article"] for r in rep["rows"]] == ["A-1", "B-2"] and rep["params"]["request"]["sizes"] == ["42"]
    assert reports.find_recent("pick", "розмір 42 зима", path=db) == rid          # той самий запит, інший запис
    assert reports.find_recent("pick", "інший запит", path=db) is None
    assert reports.list_reports(path=db)[0]["n"] == 2
    assert reports.delete_report(rid, path=db) and reports.get_report(rid, path=db) is None


def test_publish_skips_articles_already_in_queue_or_published(db):
    rows = [{"article": a, "model": ""} for a in ("A-1", "B-2", "C-3")]
    rid = reports.save_report("pick", "t", "q", rows, path=db)
    lookup = lambda arts: [{"article": "b2", "status": "published"}, {"article": "C-3", "status": "error"}]
    todo, skipped = picks.articles_to_publish(rid, listings_lookup=lookup, path=db)
    assert todo == ["A-1", "C-3"] and skipped == ["B-2"]
    todo2, _ = picks.articles_to_publish(rid, listings_lookup=lookup, limit=1, path=db)
    assert todo2 == ["A-1"]


def test_format_report_marks_unknown_and_escapes_html():
    req = picks.parse_request("42 зима")
    res = {"rows": [{"article": "A<1>", "model": "Nike & Co", "sizes": ["42"], "matched_sizes": ["42"], "buy_min": 2000,
                     "margin": None, "margin_pct": None, "unknown": ["сезон"]}], "total": 3, "error": "", "asked": 2}
    text = picks.format_report(7, "42 зима", req, res)
    assert "A&lt;1&gt;" in text and "Nike &amp; Co" in text and "не перевірено: сезон" in text and "№7" in text


def test_format_saved_handles_trend_reports():
    rep = {"id": 9, "title": "Вигідні моделі: S1", "created_at": "2026-12-12T10:00:00+00:00",
           "rows": [{"article": "A-1", "model": "Nike", "score": 81}, {"article": "B-2", "model": "", "score": None}]}
    text = picks.format_saved(rep)
    assert "№9" in text and "81/100" in text and "B-2" in text


def test_bot_menu_routes_to_picks(monkeypatch):
    flat = [getattr(button, "text", button) for row in bot.MENU.keyboard for button in row]
    assert bot.BTN_PICKS in flat and bot.BTN_PICKS in bot.MENU_BUTTONS
    called = []

    async def fake_start(update, context):
        called.append(True)

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(picks, "start", fake_start)
    monkeypatch.setattr(bot, "safe_delete", noop)
    monkeypatch.setattr(bot, "abandon", noop)
    update = SimpleNamespace(
        message=SimpleNamespace(text=bot.BTN_PICKS, message_id=1),
        effective_chat=SimpleNamespace(id=1),
        effective_user=SimpleNamespace(id=bot.config.OWNER_ID),
    )
    asyncio.run(bot.on_text(update, SimpleNamespace(user_data={}, bot=None)))
    assert called == [True]


def test_bot_routes_pick_query_text(monkeypatch):
    seen = []

    async def fake_on_text(update, context, text):
        seen.append(text)

    monkeypatch.setattr(picks, "on_text", fake_on_text)
    update = SimpleNamespace(
        message=SimpleNamespace(text="зима, розмір 42"),
        effective_chat=SimpleNamespace(id=1),
        effective_user=SimpleNamespace(id=bot.config.OWNER_ID),
    )
    context = SimpleNamespace(user_data={"mode": "picks_query"})
    asyncio.run(bot.on_text(update, context))
    assert seen == ["зима, розмір 42"]


def test_bot_routes_pk_callbacks(monkeypatch):
    seen = []

    async def fake_on_button(update, context, parts):
        seen.append(parts)

    monkeypatch.setattr(picks, "on_button", fake_on_button)
    query = SimpleNamespace(data="pk:list:0", message=SimpleNamespace(chat_id=1))
    update = SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=bot.config.OWNER_ID),
    )
    asyncio.run(bot.on_button(update, SimpleNamespace(user_data={}, bot_data={}, bot=None)))
    assert seen == [["pk", "list", "0"]]
