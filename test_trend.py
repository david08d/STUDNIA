"""Тести кнопки «Вигідні моделі» (trend.py). Без мережі й без справжнього Gemini.
Запуск:  python -m unittest test_trend -v"""
import asyncio
import json
import os
import shutil
import tempfile
import unittest
from datetime import date
from types import SimpleNamespace

import bot
import ads
import reports
import trend


def row(article, model, size, qty=1, buy="2000"):
    return {"row": 2, "model": model, "article": article, "size": size, "qty": qty, "sell": "", "buy": buy,
            "supplier": "S"}


def good(**over):
    e = {"gender": "men", "trend": 4, "brand": 5, "brand_country": "Nike, США", "best_months": [10, 11, 12, 1, 2],
         "popular_sizes": [41, 42, 43, 44], "confidence": "medium", "reason": "Класична модель."}
    e.update(over)
    return e


class TrendTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        ads.init(bot)
        trend.init(bot)
        self.old_dir = getattr(ads.config, "AD_PHOTOS_DIR", None)
        ads.config.AD_PHOTOS_DIR = os.path.join(self.tmp, "ads")
        self.calls, self.prompts = 0, []
        self.finish = "STOP"
        self.override = {}
        ads.gemini_try = self.fake
        self.today = date(2026, 11, 20)

    def tearDown(self):
        ads.config.AD_PHOTOS_DIR = self.old_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fake(self, models, parts, **kw):
        self.calls += 1
        text = parts[0]["text"]
        self.prompts.append(text)
        ids = [line.split('id="')[1].split('"')[0] for line in text.splitlines() if 'id="' in line and line[0].isdigit()]
        out = [dict(good(**self.override.get(i, {})), id=i) for i in ids if i not in self.override.get("_skip", [])]
        return {"candidates": [{"content": {"parts": [{"text": json.dumps(out, ensure_ascii=False)}]},
                                "finishReason": self.finish}]}

    def stock(self, n=3, sizes=("41", "42", "43", "44")):
        return [row(f"ART-{i}", f"Model {i}", s) for i in range(n) for s in sizes]

    # --- чиста логіка ---
    def test_season_score(self):
        self.assertEqual(trend.season_score([11, 12], 11)[0], 1.0)
        self.assertEqual(trend.season_score([12, 1], 11)[1], "сезон скоро")
        self.assertEqual(trend.season_score([10], 11)[1], "сезон закінчується")
        self.assertEqual(trend.season_score([6, 7], 11)[1], "не сезон")
        self.assertEqual(trend.season_score([], 5)[1], "круглий рік")
        self.assertEqual(trend.season_score([1], 12)[1], "сезон скоро")      # перехід через рік

    def test_size_normalization_and_coverage(self):
        have, total, frac = trend.size_coverage(["41", "42.5", "M"], [trend._nsz(x) for x in (41, "42,5", 43, "m")])
        self.assertEqual((have, total), (["41", "42.5", "M"], 4))
        self.assertAlmostEqual(frac, 0.75)

    def test_group_stock_ignores_zero_qty_and_collects_sizes(self):
        items = [row("A-1", "Nike X", "42,0"), row("A-1", "Nike X", "41", buy="1800"), row("A-1", "Nike X", "44", qty=0),
                 row("B-2", "", "M"), row("", "No article", "42")]
        g = trend.group_stock(items)
        self.assertEqual(set(g), {bot.norm_article("A-1"), bot.norm_article("B-2")})
        a = g[bot.norm_article("A-1")]
        self.assertEqual((a["sizes"], a["buy_min"]), (["41", "42"], 1800))

    def test_validate_rejects_bad_entries(self):
        self.assertIsNotNone(trend.validate(good()))
        for bad in (good(trend=9), good(brand=0), good(best_months=[13]), good(popular_sizes=[]),
                    good(confidence="sure"), {"trend": 3}, "text", None):
            self.assertIsNone(trend.validate(bad))

    def test_score_prefers_season_and_sizes(self):
        g_full = {"article": "A", "model": "A", "sizes": ["41", "42", "43", "44"], "buy_min": 0}
        g_poor = {"article": "B", "model": "B", "sizes": ["36", "47"], "buy_min": 0}
        e = trend.validate(good())
        self.assertGreater(trend.score(e, g_full, 11)["score"], trend.score(e, g_poor, 11)["score"])
        off = trend.validate(good(best_months=[6, 7]))
        self.assertGreater(trend.score(e, g_full, 11)["score"], trend.score(off, g_full, 11)["score"])
        hot = trend.validate(good(trend=5))
        cold = trend.validate(good(trend=1))
        self.assertGreater(trend.score(hot, g_full, 11)["score"], trend.score(cold, g_full, 11)["score"])
        self.assertTrue(0 <= trend.score(cold, g_poor, 6)["score"] <= 100)

    # --- запити до ШІ й кеш ---
    def test_batches_and_cache(self):
        res = trend.rank(self.stock(n=9), self.today)
        self.assertEqual(self.calls, 2)                      # 9 моделей = 8 + 1
        self.assertEqual((res["assessed"], res["total"]), (9, 9))
        res2 = trend.rank(self.stock(n=9), self.today)
        self.assertEqual(self.calls, 2)                      # усе з кешу
        self.assertEqual(len(res2["rows"]), 9)

    def test_cache_survives_restart_and_expires_next_month(self):
        trend.rank(self.stock(n=2), self.today)
        trend.init(bot)                                      # «перезапуск»: пам'ять порожня, файл лишився
        trend.rank(self.stock(n=2), self.today)
        self.assertEqual(self.calls, 1)
        trend.rank(self.stock(n=2), date(2026, 12, 2))       # інший місяць: сезон змінився, питаємо знову
        self.assertEqual(self.calls, 2)

    def test_max_new_per_run_then_continue(self):
        items = self.stock(n=30)
        r1 = trend.rank(items, self.today)
        self.assertEqual(self.calls, 3)
        self.assertEqual((r1["assessed"], r1["total"]), (24, 30))
        self.assertIn("Оцінено 24 із 30", trend.format_report(r1))
        kb = trend._kb_report(0, r1["total"] - r1["assessed"])
        self.assertIn("Оцінити ще 6", kb.inline_keyboard[0][0].text)
        r2 = trend.rank(items, self.today)
        self.assertEqual(r2["assessed"], 30)
        self.assertEqual(self.calls, 4)                      # решта 6 = ще 1 запит

    def test_invalid_answers_not_cached(self):
        self.override["_skip"] = ["ART-1"]                   # Gemini «забув» одну модель
        r = trend.rank(self.stock(n=3), self.today)
        self.assertEqual(r["assessed"], 2)
        self.override["_skip"] = []
        trend.rank(self.stock(n=3), self.today)
        self.assertEqual(self.calls, 2)                      # питали тільки про відсутню

    def test_truncated_answer_not_cached_and_reported(self):
        self.finish = "MAX_TOKENS"
        r = trend.rank(self.stock(n=2), self.today)
        self.assertEqual(r["assessed"], 0)
        self.assertIn("обрізав", r["error"])
        self.assertFalse(os.path.exists(trend._cache_path()))

    def test_gemini_error_keeps_partial_results(self):
        real = self.fake
        state = {"n": 0}

        def flaky(models, parts, **kw):
            state["n"] += 1
            if state["n"] == 2:
                raise ads.AdError("Досягнуто денний ліміт")
            return real(models, parts, **kw)
        ads.gemini_try = flaky
        r = trend.rank(self.stock(n=12), self.today)
        self.assertEqual(r["assessed"], 8)
        self.assertIn("ліміт", trend.format_report(r))

    def test_widest_size_run_is_assessed_first(self):
        items = [row(f"N-{i}", f"Narrow {i}", s) for i in range(30) for s in ("40", "41", "42")]
        items += [row(f"W-{i}", f"Wide {i}", s) for i in range(3) for s in ("39", "40", "41", "42", "43", "44")]
        trend.rank(items, self.today)
        asked = "\n".join(self.prompts)
        for i in range(3):
            self.assertIn(f"W-{i}", asked)                   # широкий ряд розмірів потрапив у перші 24
        self.assertEqual(self.prompts[0].count('id="W-'), 3)  # і в перший запит

    def test_big_output_limit_is_requested(self):
        seen = {}

        def spy(models, parts, **kw):
            seen.update(kw)
            return self.fake(models, parts, **kw)
        ads.gemini_try = spy
        trend.rank(self.stock(n=1), self.today)
        self.assertGreaterEqual(seen["max_tokens"], 8192)

    def test_gemini_call_uses_max_tokens_override(self):
        bodies = []

        class Resp:
            status_code = 200
            text = "{}"

            def json(self):
                return {"candidates": []}
        old = (ads.requests.post, ads.usage_take, getattr(ads.config, "GEMINI_API_KEY", None))
        ads.requests.post = lambda url, json=None, **k: bodies.append(json) or Resp()
        ads.usage_take = lambda search: None
        ads.config.GEMINI_API_KEY = "test-key"
        try:
            ads.gemini_call("m", [{"text": "x"}], max_tokens=7777)
            ads.gemini_call("m", [{"text": "x"}])
        finally:
            ads.requests.post, ads.usage_take, ads.config.GEMINI_API_KEY = old
        self.assertEqual(bodies[0]["generationConfig"]["maxOutputTokens"], 7777)
        self.assertEqual(bodies[1]["generationConfig"]["maxOutputTokens"], int(ads.cfg("AD_MAX_OUTPUT_TOKENS", 8192)))

    def test_corrupt_cache_does_not_break(self):
        trend.rank(self.stock(n=1), self.today)
        for junk in ("{не json", "[]", '{"entries": 5}', ""):
            with open(trend._cache_path(), "w", encoding="utf-8") as f:
                f.write(junk)
            trend.rank(self.stock(n=1), self.today)
        self.assertGreaterEqual(self.calls, 2)

    def test_prompt_has_models_date_and_ukraine(self):
        trend.rank([row("ART-9", "Nike <Air>", s) for s in ("41", "42", "43")], self.today)
        p = self.prompts[0]
        self.assertIn("ART-9", p)
        self.assertIn("20.11.2026", p)
        self.assertIn("Україні", p)

    # --- звіт ---
    def test_report_sorted_escaped_and_limited(self):
        self.override["ART-1"] = {"trend": 5}
        self.override["ART-2"] = {"confidence": "low"}
        self.override["X-<1>"] = {"trend": 5, "popular_sizes": [42]}
        items = self.stock(n=12) + [row("X-<1>", "A & <b>B</b>", s) for s in ("41", "42", "43")]
        res = trend.rank(items, self.today)
        text = trend.format_report(res)
        self.assertLess(text.index("Model 1"), text.index("Model 0"))        # найвищий бал першим
        self.assertIn("A &amp; &lt;b&gt;B&lt;/b&gt;", text)
        self.assertNotIn("<b>B</b>", text)
        self.assertEqual(text.count("/100"), trend.TOP)
        self.assertLess(len(text), 4096)
        self.assertIn("не факт", text)

    def test_report_marks_low_confidence(self):
        self.override["ART-0"] = {"confidence": "low"}
        text = trend.format_report(trend.rank(self.stock(n=2), self.today))
        self.assertEqual(text.count("ШІ не впевнений"), 1)

    def test_low_confidence_lowers_score(self):
        g = {"article": "A", "model": "A", "sizes": ["41", "42", "43", "44"], "buy_min": 0}
        sure = trend.score(trend.validate(good(confidence="high")), g, 11)["score"]
        guess = trend.score(trend.validate(good(confidence="low")), g, 11)["score"]
        self.assertLess(guess, sure)
        self.assertAlmostEqual(guess, sure * trend.LOW_CONFIDENCE_FACTOR, delta=1)

    def test_report_for_empty_stock(self):
        self.assertIn("Немає моделей", trend.format_report(trend.rank([row("A", "M", "42", qty=0)], self.today)))

    # --- меню бота ---
    def test_menu_has_button_and_routes_to_trend(self):
        flat = [b for r in bot.MENU.keyboard for b in r]
        flat = [getattr(b, "text", b) for b in flat]
        self.assertIn(bot.BTN_TREND, flat)
        self.assertIn(bot.BTN_TREND, bot.MENU_BUTTONS)
        called = []

        async def fake_start(update, context):
            called.append(1)

        async def noop(*a, **k):
            return None
        old = (trend.start, bot.safe_delete, bot.abandon)
        trend.start, bot.safe_delete, bot.abandon = fake_start, noop, noop
        try:
            upd = SimpleNamespace(message=SimpleNamespace(text=bot.BTN_TREND, message_id=1),
                                  effective_chat=SimpleNamespace(id=1),
                                  effective_user=SimpleNamespace(id=bot.config.OWNER_ID))
            ctx = SimpleNamespace(user_data={}, bot=None)
            asyncio.run(bot.on_text(upd, ctx))
        finally:
            trend.start, bot.safe_delete, bot.abandon = old
        self.assertEqual(called, [1])

    # --- постачальники й мінімум розмірів ---
    def test_min_sizes_boundary(self):
        items = [row("A-2", "Two sizes", s) for s in ("41", "42")] + [row("A-3", "Three sizes", s) for s in ("41", "42", "43")]
        g = trend.group_stock(items, None, trend.MIN_SIZES)
        self.assertEqual(set(g), {bot.norm_article("A-3")})          # рівно 2 розміри не підходить, 3 підходить

    def test_sizes_not_merged_between_suppliers(self):
        items = []
        for sup, sizes in (("S1", ("41", "42")), ("S2", ("43", "44"))):
            items += [dict(row("M-1", "Split", s), supplier=sup) for s in sizes]
        self.assertEqual(trend.list_suppliers(items), [])             # у кожного лише 2 розміри
        self.assertEqual(trend.rank(items, self.today, "S1")["total"], 0)

    def test_list_suppliers_and_filter(self):
        items = ([dict(row(f"A-{i}", f"A{i}", s), supplier="Alpha") for i in range(3) for s in ("41", "42", "43")]
                 + [dict(row("B-1", "B1", s), supplier="Beta") for s in ("40", "41", "42", "43")]
                 + [dict(row("C-1", "C1", s), supplier="Gamma") for s in ("40", "41")]
                 + [dict(row("D-1", "D1", s, qty=0), supplier="Delta") for s in ("40", "41", "42")]
                 + [dict(row("E-1", "E1", s), supplier="") for s in ("40", "41", "42")])
        self.assertEqual(trend.list_suppliers(items),
                         [("Alpha", 3), (trend.NO_SUPPLIER, 1), ("Beta", 1)])
        res = trend.rank(items, self.today, "Beta")
        self.assertEqual((res["total"], res["assessed"]), (1, 1))
        self.assertEqual(self.prompts[0].count('id="'), 1)
        self.assertIn("Beta", trend.format_report(res))
        res0 = trend.rank(items, self.today, trend.NO_SUPPLIER)
        self.assertEqual(res0["total"], 1)

    def test_cache_shared_between_suppliers(self):
        a = [dict(row("M-1", "Same", s), supplier="S1") for s in ("41", "42", "43")]
        b = [dict(row("M-1", "Same", s), supplier="S2") for s in ("41", "42", "43")]
        trend.rank(a, self.today, "S1")
        trend.rank(b, self.today, "S2")
        self.assertEqual(self.calls, 1)                              # та сама модель: оцінка вже є

    # --- Telegram: вибір постачальника ---
    def _tg(self, items):
        said, spawned = [], []

        async def say(ctx, chat, text, **k):
            said.append((text, k))
            return SimpleNamespace(message_id=len(said))

        async def noop(*a, **k):
            return None

        def spawn(c):
            spawned.append(c)
        old = {n: getattr(bot, n) for n in ("say", "spawn", "clear", "safe_answer", "load_stock")}
        bot.say, bot.spawn, bot.clear, bot.safe_answer = say, spawn, noop, noop
        bot.load_stock = lambda: (items, {})
        return said, spawned, old

    def _restore(self, old):
        for n, f in old.items():
            setattr(bot, n, f)

    def _items(self):
        return ([dict(row(f"A-{i}", f"A{i}", s), supplier="Alpha") for i in range(2) for s in ("41", "42", "43")]
                + [dict(row("B-1", "B1", s), supplier="Beta") for s in ("40", "41", "42")])

    def test_button_shows_supplier_picker(self):
        said, spawned, old = self._tg(self._items())
        try:
            ctx = SimpleNamespace(user_data={})
            asyncio.run(trend.start(SimpleNamespace(effective_chat=SimpleNamespace(id=1)), ctx))
        finally:
            self._restore(old)
        self.assertEqual(spawned, [])                                # Gemini ще не викликано
        kb = said[-1][1]["reply_markup"].inline_keyboard
        self.assertEqual([r[0].text for r in kb[:2]], ["Alpha (2)", "Beta (1)"])
        self.assertEqual(kb[0][0].callback_data, "tr:s:0")
        self.assertEqual(ctx.user_data["trend_suppliers"], ["Alpha", "Beta"])
        self.assertEqual(self.calls, 0)

    def _press(self, data, ctx, items):
        said, spawned, old = self._tg(items)
        try:
            q = SimpleNamespace(data=data, message=SimpleNamespace(chat_id=1, message_id=5))
            upd = SimpleNamespace(callback_query=q, effective_chat=SimpleNamespace(id=1))
            asyncio.run(trend.on_button(upd, ctx, data.split(":")))
            for c in spawned:
                asyncio.run(c)
        finally:
            self._restore(old)
        return said

    def test_pick_supplier_runs_assessment_and_offers_more(self):
        items = ([dict(row(f"A-{i}", f"A{i}", s), supplier="Alpha") for i in range(30) for s in ("41", "42", "43")])
        ctx = SimpleNamespace(user_data={"trend_suppliers": ["Alpha"]})
        said = self._press("tr:s:0", ctx, items)
        self.assertEqual(self.calls, 3)
        text, kw = said[-1]
        self.assertIn("Alpha", text)
        labels = [b.text for r in kw["reply_markup"].inline_keyboard for b in r]
        self.assertIn("➕ Оцінити ще 6", labels)
        self.assertIn("📋 Інший постачальник", labels)
        self.assertFalse(ctx.user_data["trend_busy"])
        self._press("tr:s:0", ctx, items)                            # «ще»: оцінює решту
        self.assertEqual(self.calls, 4)

    def test_stale_or_busy_button_is_safe(self):
        said = self._press("tr:s:5", SimpleNamespace(user_data={"trend_suppliers": ["Alpha"]}), self._items())
        self.assertIn("застарів", said[-1][0])
        said = self._press("tr:s:0", SimpleNamespace(user_data={}), self._items())
        self.assertIn("застарів", said[-1][0])
        said = self._press("tr:s:0", SimpleNamespace(user_data={"trend_suppliers": ["Alpha"], "trend_busy": True}), self._items())
        self.assertIn("вже йде", said[-1][0])
        self.assertEqual(self.calls, 0)

    def test_other_supplier_button_shows_picker_again(self):
        said = self._press("tr:p:0", SimpleNamespace(user_data={}), self._items())
        self.assertIn("Обери постачальника", said[-1][0])

    def test_bot_routes_tr_callbacks(self):
        seen = []

        async def fake(update, context, parts):
            seen.append(parts)
        old = trend.on_button
        trend.on_button = fake
        try:
            q = SimpleNamespace(data="tr:s:2", message=SimpleNamespace(chat_id=1, message_id=5))
            asyncio.run(bot.on_button(SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=bot.config.OWNER_ID)),
                                      SimpleNamespace(user_data={}, bot_data={}, bot=None)))
        finally:
            trend.on_button = old
        self.assertEqual(seen, [["tr", "s", "2"]])


def test_trend_job_saves_report_and_offers_saved_reports(monkeypatch):
    saved = []
    sent = []
    result = {
        "rows": [{"group": {"article": "A-1", "model": "Nike"}, "score": 85}],
        "total": 1, "assessed": 1, "error": "",
    }

    async def clear(context, kind):
        return None

    async def say(context, chat_id, text, **kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(
        trend, "B",
        SimpleNamespace(load_stock=lambda: ([{"article": "A-1"}], {}),
                       clear=clear, say=say, CANCEL_BTN=bot.CANCEL_BTN),
    )
    monkeypatch.setattr(trend, "rank", lambda items, today, supplier: result)
    monkeypatch.setattr(trend, "format_report", lambda res: "report")
    monkeypatch.setattr(reports, "save_report", lambda *args: saved.append(args))

    context = SimpleNamespace(user_data={"trend_busy": True})
    asyncio.run(trend._job(context, 1, 0, "Supplier"))

    assert saved == [(
        "trend", "Вигідні моделі: Supplier", "Supplier",
        [{"article": "A-1", "model": "Nike", "score": 85}],
    )]
    buttons = [
        button for row in sent[0]["reply_markup"].inline_keyboard for button in row
    ]
    assert any(button.callback_data == "pk:list:0" for button in buttons)
    assert context.user_data["trend_busy"] is False


if __name__ == "__main__":
    unittest.main()
