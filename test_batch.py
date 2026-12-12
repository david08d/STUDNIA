import asyncio
import hashlib
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import batch
import bot
import db
import market
import shafa


class BatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "batch.db"
        db.init_db(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def runtime(self, article="A-1"):
        group = {"article": article, "model": "Test model", "rows": []}
        product = {
            "article": article, "model": "Test model", "sizes": ["38"],
            "buy_min": 0, "buy_max": 0,
        }
        ads = SimpleNamespace(
            find_candidates=mock.Mock(return_value=([group], False)),
            build_product=mock.Mock(return_value=product),
            saved_photos=mock.Mock(return_value=["ads/A-1/01.jpg"]),
            ai_cache_last_box=mock.Mock(return_value="with"),
            make_listing=mock.Mock(),
            shafa_data=mock.Mock(),
            get_market=mock.Mock(return_value={
                "median": 3000, "min": 2500, "max": 3500, "count": 5,
            }),
            price_options=mock.Mock(
                side_effect=lambda product, market: [
                    ("без коробки −500", market["median"] - 500)
                ],
            ),
            write_sell_price=mock.Mock(return_value=2),
        )
        bot_module = SimpleNamespace(norm_article=lambda value: str(value).replace("-", "").lower())
        return ads, bot_module, product

    def generated_listing(self, title="Generated title"):
        return {
            "title": title,
            "description": "Generated description",
            "brand": "Nike",
            "ai": {"brand": "Nike"},
        }

    def test_parse_and_enqueue_articles_as_queued_listing_jobs(self):
        job_ids = batch.enqueue_articles(" A-1 \n\nB-2\n", db_path=self.db_path)

        jobs = db.jobs_by_status("queued", db_path=self.db_path)
        self.assertEqual(len(job_ids), 2)
        self.assertEqual([job["article"] for job in jobs], ["A-1", "B-2"])
        self.assertTrue(all(job["kind"] == "listing" for job in jobs))

    def test_batch_menu_button_routes_to_start(self):
        flat = [getattr(button, "text", button) for row in bot.MENU.keyboard for button in row]
        self.assertIn(bot.BTN_BATCH, flat)
        self.assertIn(bot.BTN_BATCH, bot.MENU_BUTTONS)
        called = []

        async def fake_start(update, context):
            called.append(True)

        async def noop(*args, **kwargs):
            return None

        old = (batch.start, bot.safe_delete, bot.abandon)
        batch.start, bot.safe_delete, bot.abandon = fake_start, noop, noop
        try:
            update = SimpleNamespace(
                message=SimpleNamespace(text=bot.BTN_BATCH, message_id=1),
                effective_chat=SimpleNamespace(id=1),
                effective_user=SimpleNamespace(id=bot.config.OWNER_ID),
            )
            asyncio.run(bot.on_text(update, SimpleNamespace(user_data={}, bot=None)))
            update.effective_user = SimpleNamespace(id=bot.config.OWNER_ID + 1)
            asyncio.run(bot.on_text(update, SimpleNamespace(user_data={}, bot=None)))
        finally:
            batch.start, bot.safe_delete, bot.abandon = old
        self.assertEqual(called, [True])

    def test_batch_text_mode_routes_article_list(self):
        seen = []

        async def fake_on_text(update, context, text):
            seen.append(text)

        old = batch.on_text
        batch.on_text = fake_on_text
        try:
            update = SimpleNamespace(
                message=SimpleNamespace(text="A-1\nB-2", message_id=1),
                effective_chat=SimpleNamespace(id=1),
                effective_user=SimpleNamespace(id=bot.config.OWNER_ID),
            )
            context = SimpleNamespace(user_data={"mode": "batch_articles"}, bot=None)
            asyncio.run(bot.on_text(update, context))
        finally:
            batch.on_text = old
        self.assertEqual(seen, ["A-1\nB-2"])

    def test_bot_routes_bt_callbacks(self):
        seen = []

        async def fake_on_button(update, context, parts):
            seen.append(parts)

        old = batch.on_button
        batch.on_button = fake_on_button
        try:
            query = SimpleNamespace(
                data="bt:q:20",
                message=SimpleNamespace(chat_id=1, message_id=5),
            )
            update = SimpleNamespace(
                callback_query=query,
                effective_user=SimpleNamespace(id=bot.config.OWNER_ID),
            )
            context = SimpleNamespace(user_data={}, bot_data={}, bot=None)
            asyncio.run(bot.on_button(update, context))
        finally:
            batch.on_button = old
        self.assertEqual(seen, [["bt", "q", "20"]])

    def test_next_on_shafa_uses_oldest_ready_and_marks_filled(self):
        db.upsert_listing("OLD-1", "shafa", "ready", "Old title", 2500, self.db_path)
        db.upsert_listing("NEW-2", "shafa", "ready", "New title", 3000, self.db_path)
        with db._connect(self.db_path) as connection:
            connection.execute(
                "UPDATE listings SET updated_at = ? WHERE article = ?",
                ("2026-01-01T00:00:00+00:00", "OLD-1"),
            )
            connection.execute(
                "UPDATE listings SET updated_at = ? WHERE article = ?",
                ("2026-02-01T00:00:00+00:00", "NEW-2"),
            )
        runtime, bot_module, product = self.runtime("OLD-1")
        listing = {
            "title": "Generated title",
            "description": "Description",
            "ai": {"sizes": {}, "brand": "Nike"},
        }
        runtime.make_listing.return_value = listing
        runtime.shafa_data.return_value = {"title": "Old title", "price": None}
        runtime.saved_photos.return_value = []
        shafa = SimpleNamespace(
            playwright_ok=mock.Mock(return_value=True),
            start=mock.Mock(return_value=object()),
            report_text=mock.Mock(return_value="Form filled"),
        )
        messages = SimpleNamespace(
            say=mock.AsyncMock(),
            safe_answer=mock.AsyncMock(),
        )
        query = SimpleNamespace(
            message=SimpleNamespace(chat_id=1, message_id=5),
            edit_message_text=mock.AsyncMock(),
        )
        context = SimpleNamespace(user_data={})
        update = SimpleNamespace(callback_query=query)

        with mock.patch.object(db, "DB_PATH", self.db_path), \
                mock.patch("batch._runtime", return_value=(runtime, bot_module)), \
                mock.patch("batch._shafa_module", return_value=shafa), \
                mock.patch("batch.B", messages):
            asyncio.run(batch.on_button(update, context, ["bt", "next"]))

        self.assertEqual(db.oldest_listing(db_path=self.db_path)["article"], "NEW-2")
        self.assertEqual(
            db.listings_by_articles(["OLD-1"], db_path=self.db_path)[0]["status"],
            "filled",
        )
        runtime.make_listing.assert_called_once_with(
            product, None, [], reuse_saved=True,
        )
        self.assertEqual(runtime.shafa_data.call_args.args[0]["price"], 2500)
        self.assertEqual(runtime.shafa_data.call_args.args[0]["photos"], [])
        self.assertTrue(any(
            "Немає фото" in call.args[2] for call in messages.say.await_args_list
        ))
        shafa.start.assert_called_once_with(
            {"title": "Old title", "price": 2500},
            mock.ANY,
            mock.ANY,
        )
        markup = query.edit_message_text.await_args.kwargs["reply_markup"]
        labels = [button.text for row in markup.inline_keyboard for button in row]
        self.assertEqual(labels, ["🚀 Заповнити всі готові"])

    def test_next_on_shafa_warns_when_price_is_missing(self):
        db.upsert_listing("A-1", "shafa", "ready", "Title", None, self.db_path)
        runtime, bot_module, _product = self.runtime()
        runtime.make_listing.return_value = {
            "title": "Generated title",
            "description": "Description",
            "ai": {"sizes": {}, "brand": "Nike"},
        }
        runtime.shafa_data.return_value = {"title": "Title", "price": 999}
        shafa_module = SimpleNamespace(
            playwright_ok=mock.Mock(return_value=True),
            start=mock.Mock(return_value=object()),
            report_text=mock.Mock(return_value="Form filled"),
        )
        messages = SimpleNamespace(
            say=mock.AsyncMock(),
            safe_answer=mock.AsyncMock(),
        )
        query = SimpleNamespace(
            message=SimpleNamespace(chat_id=1, message_id=5),
            edit_message_text=mock.AsyncMock(),
        )

        with mock.patch.object(db, "DB_PATH", self.db_path), \
                mock.patch("batch._runtime", return_value=(runtime, bot_module)), \
                mock.patch("batch._shafa_module", return_value=shafa_module), \
                mock.patch("batch.B", messages):
            asyncio.run(batch.on_button(
                SimpleNamespace(callback_query=query),
                SimpleNamespace(user_data={}),
                ["bt", "next"],
            ))

        shafa_module.start.assert_called_once()
        self.assertIsNone(shafa_module.start.call_args.args[0]["price"])
        self.assertTrue(any("⚠ ціни немає" in call.args[2] for call in messages.say.await_args_list))

    def test_shafa_fill_report_includes_price_field(self):
        page = SimpleNamespace(wait_for_timeout=mock.Mock())
        report = []
        with mock.patch("shafa._set_value", return_value=(True, "")) as set_value:
            shafa.fill_form(page, {"price": 2500}, report)

        set_value.assert_called_once_with(page, "price", 2500)
        self.assertEqual(report, [("Ціна", True, "")])
        self.assertIn("✅ Ціна", shafa.report_text({"error": "", "report": report}))

    def test_next_on_shafa_with_no_ready_rows_shows_done_message(self):
        query = SimpleNamespace(
            message=SimpleNamespace(chat_id=1, message_id=5),
            edit_message_text=mock.AsyncMock(),
        )
        with mock.patch.object(db, "DB_PATH", self.db_path):
            asyncio.run(batch.on_button(
                SimpleNamespace(callback_query=query),
                SimpleNamespace(user_data={}),
                ["bt", "next"],
            ))
        query.edit_message_text.assert_awaited_once_with(
            "Усі оголошення з пакета вже оброблені",
        )

    def test_published_callback_marks_current_listing(self):
        db.upsert_listing("A-1", "shafa", "filled", "Title", 2500, self.db_path)
        query = SimpleNamespace(
            message=SimpleNamespace(chat_id=1, message_id=5),
            edit_message_text=mock.AsyncMock(),
        )
        with mock.patch.object(db, "DB_PATH", self.db_path), mock.patch("batch.B", SimpleNamespace(
                safe_answer=mock.AsyncMock())):
            asyncio.run(batch.on_button(
                SimpleNamespace(callback_query=query),
                SimpleNamespace(user_data={"shafa_current_article": "A-1"}),
                ["bt", "published"],
            ))
        self.assertEqual(
            db.listings_by_articles(["A-1"], db_path=self.db_path)[0]["status"],
            "published",
        )

    def test_supplier_enqueue_deduplicates_and_skips_out_of_stock(self):
        stock = [
            {"article": "A-1", "supplier": "Acme", "qty": 2},
            {"article": "A1", "supplier": "Acme", "qty": 1},
            {"article": "B-2", "supplier": "Acme", "qty": 0},
            {"article": "C-3", "supplier": "Other", "qty": 3},
        ]
        loader = lambda: (stock, {})

        job_ids = batch.enqueue_supplier("acme", 20, db_path=self.db_path, stock_loader=loader)

        self.assertEqual(len(job_ids), 1)
        self.assertEqual(db.jobs_by_status("queued", db_path=self.db_path)[0]["article"], "A-1")
        self.assertEqual(batch.available_suppliers(stock_loader=loader), ["Acme", "Other"])

    def test_process_generates_with_saved_photos_reuses_cache_and_saves_result(self):
        db.add_job("listing", "A-1", status="queued", db_path=self.db_path)
        runtime, bot_module, product = self.runtime()
        generator = mock.Mock(return_value=self.generated_listing())

        with mock.patch("batch._runtime", return_value=(runtime, bot_module)), \
                mock.patch("batch.GEMINI_REQUEST_INTERVAL", 0):
            result = asyncio.run(batch.process_jobs(
                db_path=self.db_path,
                listing_generator=generator,
            ))

        self.assertEqual(result, {"ready": 1, "incomplete": 0, "error": 0})
        generator.assert_called_once_with(
            product, None, ["ads/A-1/01.jpg"], reuse_saved=True,
        )
        runtime.get_market.assert_called_once_with(product, False)
        runtime.price_options.assert_called_once_with(
            dict(product, box="without"),
            {"median": 3000, "min": 2500, "max": 3500, "count": 5},
        )
        runtime.write_sell_price.assert_not_called()
        market_cache = db.get_market_price("A-1", db_path=self.db_path)
        self.assertEqual(market_cache["source"], "opensearch")
        self.assertEqual((market_cache["median"], market_cache["min_price"],
                          market_cache["max_price"], market_cache["count"]),
                         (3000, 2500, 3500, 5))
        job = db.jobs_by_status("ready", db_path=self.db_path)[0]
        self.assertEqual(job["article"], "A-1")
        with db._connect(self.db_path) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT platform, status, title, price, price_min, price_max, "
                    "analogs_count, price_status, photos_count, photo_source FROM listings"
                ).fetchone(),
                ("shafa", "ready", "Generated title", 2500, 2500, 3500, 5, "suggested", 1, "own"),
            )

    def test_batch_downloads_web_photos_before_generating_listing(self):
        db.add_job("listing", "A-1", status="queued", db_path=self.db_path)
        runtime, bot_module, product = self.runtime()
        runtime.saved_photos.return_value = []
        runtime.get_market.return_value = {
            "median": 3000, "min": 2500, "max": 3500, "count": 5,
            "links": [("Shop · 3000₴", "https://shop.example/item")],
        }
        generator = mock.Mock(return_value=self.generated_listing())
        downloaded = ["ads/A-1/01.jpg", "ads/A-1/02.jpg"]

        with mock.patch("batch._runtime", return_value=(runtime, bot_module)), \
                mock.patch("batch._download_web_photos", return_value=downloaded) as fetch_photos, \
                mock.patch("batch.GEMINI_REQUEST_INTERVAL", 0):
            result = asyncio.run(batch.process_jobs(
                db_path=self.db_path,
                listing_generator=generator,
            ))

        self.assertEqual(result, {"ready": 1, "incomplete": 0, "error": 0})
        fetch_photos.assert_called_once_with(
            runtime, "A-1", [("Shop · 3000₴", "https://shop.example/item")],
        )
        generator.assert_called_once_with(product, None, downloaded, reuse_saved=True)
        listing = db.listings_by_articles(["A-1"], db_path=self.db_path)[0]
        self.assertEqual(listing["photos_count"], 2)
        self.assertEqual(listing["photo_source"], "web")
        self.assertIn("📷 2 (з мережі)", batch._ready_listing_line(listing))
        runtime.get_market.assert_called_once_with(product, False)

    def test_web_photo_lookup_keeps_fresh_database_market_price(self):
        db.add_job("listing", "A-1", status="queued", db_path=self.db_path)
        db.upsert_market_price(
            "A-1", 2800, 2500, 3100, 5, "opensearch", db_path=self.db_path,
        )
        runtime, bot_module, _product = self.runtime()
        runtime.saved_photos.return_value = []
        runtime.get_market.return_value = {
            "median": 3200, "min": 3000, "max": 3400, "count": 5,
            "links": [("Shop · 3200₴", "https://shop.example/item")],
        }

        with mock.patch("batch._runtime", return_value=(runtime, bot_module)), \
                mock.patch("batch._download_web_photos", return_value=["ads/A-1/01.jpg"]), \
                mock.patch("batch.GEMINI_REQUEST_INTERVAL", 0):
            asyncio.run(batch.process_jobs(
                db_path=self.db_path,
                listing_generator=mock.Mock(return_value=self.generated_listing()),
            ))

        listing = db.listings_by_articles(["A-1"], db_path=self.db_path)[0]
        self.assertEqual(listing["price"], 2300)
        self.assertEqual(listing["photo_source"], "web")
        runtime.get_market.assert_called_once_with(mock.ANY, False)

    def test_market_photo_download_skips_small_and_duplicate_jpegs_and_caps_at_eight(self):
        def jpeg(width, height):
            return (
                b"\xff\xd8\xff\xc0\x00\x11\x08"
                + height.to_bytes(2, "big")
                + width.to_bytes(2, "big")
                + b"\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00\xff\xd9"
            )

        page_url = "https://shop.example/item"
        image_urls = {
            "https://shop.example/small.jpg": jpeg(399, 600),
            "https://shop.example/duplicate-a.jpg": jpeg(800, 800),
            "https://shop.example/duplicate-b.jpg": jpeg(800, 800),
        }
        image_urls.update({
            "https://shop.example/unique-{}.jpg".format(index): jpeg(800 + index, 900)
            for index in range(8)
        })
        page_html = (
            '<meta property="og:image" content="/small.jpg">'
            + "".join('<img src="/{}">'.format(url.rsplit("/", 1)[-1]) for url in image_urls
                      if "small" not in url)
        )

        def fake_get(url, **_kwargs):
            if url == page_url:
                return SimpleNamespace(status_code=200, text=page_html)
            return SimpleNamespace(status_code=200, content=image_urls[url])

        with tempfile.TemporaryDirectory() as folder, \
                mock.patch("market.requests.get", side_effect=fake_get) as get:
            paths = market.download_product_photos([("Shop", page_url)], folder)

            self.assertEqual(len(paths), 8)
            self.assertEqual(
                [Path(path).name for path in paths],
                ["01.jpg", "02.jpg", "03.jpg", "04.jpg", "05.jpg", "06.jpg", "07.jpg", "08.jpg"],
            )
            saved_hashes = {hashlib.sha256(Path(path).read_bytes()).hexdigest() for path in paths}
            self.assertEqual(len(saved_hashes), 8)
            get.reset_mock()
            self.assertEqual(market.download_product_photos([("Shop", page_url)], folder), [])
            get.assert_not_called()

    def test_too_few_market_analogs_leaves_price_empty_and_records_photo_count(self):
        db.add_job("listing", "A-1", status="queued", db_path=self.db_path)
        runtime, bot_module, product = self.runtime()
        runtime.get_market.return_value = {
            "median": 3000, "min": 2800, "max": 3200, "count": 2,
        }
        runtime.saved_photos.return_value = []
        generator = mock.Mock(return_value=self.generated_listing())

        with mock.patch("batch._runtime", return_value=(runtime, bot_module)), \
                mock.patch("batch.GEMINI_REQUEST_INTERVAL", 0):
            result = asyncio.run(batch.process_jobs(
                db_path=self.db_path,
                listing_generator=generator,
            ))

        self.assertEqual(result, {"ready": 0, "incomplete": 1, "error": 0})
        listing = db.listings_by_articles(["A-1"], db_path=self.db_path)[0]
        self.assertEqual(listing["status"], "incomplete")
        self.assertEqual(json.loads(listing["missing"]), ["ціна", "фото"])
        self.assertIsNone(listing["price"])
        self.assertEqual(listing["price_status"], "мало даних")
        self.assertEqual(listing["analogs_count"], 2)
        self.assertEqual((listing["price_min"], listing["price_max"]), (2800, 3200))
        self.assertEqual(listing["photos_count"], 0)
        runtime.price_options.assert_not_called()

    def test_missing_generated_fields_are_saved_as_incomplete(self):
        db.add_job("listing", "A-1", status="queued", db_path=self.db_path)
        runtime, bot_module, _product = self.runtime()
        generator = mock.Mock(return_value={"title": "Generated title"})

        with mock.patch("batch._runtime", return_value=(runtime, bot_module)), \
                mock.patch("batch.GEMINI_REQUEST_INTERVAL", 0):
            result = asyncio.run(batch.process_jobs(
                db_path=self.db_path,
                listing_generator=generator,
            ))

        self.assertEqual(result, {"ready": 0, "incomplete": 1, "error": 0})
        listing = db.listings_by_articles(["A-1"], db_path=self.db_path)[0]
        self.assertEqual(listing["status"], "incomplete")
        self.assertEqual(json.loads(listing["missing"]), ["опис", "бренд"])

    def test_repeated_article_reuses_market_result_within_batch(self):
        db.add_job("listing", "A-1", status="queued", db_path=self.db_path)
        db.add_job("listing", "A-1", status="queued", db_path=self.db_path)
        runtime, bot_module, _ = self.runtime()
        generator = mock.Mock(return_value=self.generated_listing())

        with mock.patch("batch._runtime", return_value=(runtime, bot_module)), \
                mock.patch("batch.GEMINI_REQUEST_INTERVAL", 0):
            result = asyncio.run(batch.process_jobs(
                db_path=self.db_path,
                listing_generator=generator,
            ))

        self.assertEqual(result, {"ready": 2, "incomplete": 0, "error": 0})
        runtime.get_market.assert_called_once()

    def test_fresh_database_market_price_skips_existing_market_search(self):
        db.add_job("listing", "A-1", status="queued", db_path=self.db_path)
        db.upsert_market_price(
            "A-1", 2800, 2500, 3100, 4, "opensearch", db_path=self.db_path,
        )
        runtime, bot_module, product = self.runtime()
        generator = mock.Mock(return_value=self.generated_listing())

        with mock.patch("batch._runtime", return_value=(runtime, bot_module)), \
                mock.patch("batch.GEMINI_REQUEST_INTERVAL", 0):
            result = asyncio.run(batch.process_jobs(
                db_path=self.db_path,
                listing_generator=generator,
            ))

        self.assertEqual(result, {"ready": 1, "incomplete": 0, "error": 0})
        runtime.get_market.assert_not_called()
        runtime.price_options.assert_called_once_with(
            dict(product, box="without"),
            {"median": 2800, "min": 2500, "max": 3100, "count": 4, "cached": True},
        )
        self.assertEqual(
            db.listings_by_articles(["A-1"], db_path=self.db_path)[0]["price"],
            2300,
        )

    def test_expired_database_price_uses_existing_market_cache(self):
        db.add_job("listing", "A-1", status="queued", db_path=self.db_path)
        db.upsert_market_price(
            "A-1", 2000, 1800, 2200, 4, "opensearch",
            db_path=self.db_path,
            updated_at=datetime.now(timezone.utc) - timedelta(days=8),
        )
        runtime, bot_module, product = self.runtime()
        market_date = datetime.now() - timedelta(days=2)
        runtime.get_market.return_value = {
            "median": 3200, "min": 3000, "max": 3400, "count": 4,
            "cached": True, "when": market_date,
        }
        generator = mock.Mock(return_value=self.generated_listing())

        with mock.patch("batch._runtime", return_value=(runtime, bot_module)), \
                mock.patch("batch.GEMINI_REQUEST_INTERVAL", 0):
            asyncio.run(batch.process_jobs(
                db_path=self.db_path,
                listing_generator=generator,
            ))

        runtime.get_market.assert_called_once_with(product, False)
        self.assertEqual(
            db.get_market_price("A-1", db_path=self.db_path)["source"],
            "market_sheet",
        )
        self.assertEqual(
            db.listings_by_articles(["A-1"], db_path=self.db_path)[0]["price"],
            2700,
        )

    def test_apply_callback_is_the_only_path_that_writes_sell_price(self):
        job_id = db.add_job("listing", "A-1", status="ready", db_path=self.db_path)
        db.upsert_listing(
            "A-1", "shafa", "ready", "Title", 2850, self.db_path,
            price_min=2500, price_max=3500, analogs_count=5,
            price_status="suggested", photos_count=1,
        )
        runtime, _bot_module, _product = self.runtime()
        query = SimpleNamespace(
            message=SimpleNamespace(chat_id=1, message_id=5),
            edit_message_text=mock.AsyncMock(),
        )
        with mock.patch.object(db, "DB_PATH", self.db_path), \
                mock.patch("batch._runtime", return_value=(runtime, None)), \
                mock.patch("batch.B", SimpleNamespace(safe_answer=mock.AsyncMock())):
            asyncio.run(batch.on_button(
                SimpleNamespace(callback_query=query),
                SimpleNamespace(user_data={"batch_job_ids": [job_id]}),
                ["bt", "apply"],
            ))

        runtime.write_sell_price.assert_called_once_with("A-1", 2850)
        self.assertEqual(
            db.listings_by_articles(["A-1"], db_path=self.db_path)[0]["price_status"],
            "applied",
        )

    def test_ready_results_show_photo_count_price_and_apply_button(self):
        job_id = db.add_job("listing", "A-1", status="ready", db_path=self.db_path)
        db.upsert_listing(
            "A-1", "shafa", "ready", "Title", 2850, self.db_path,
            price_min=2500, price_max=3500, analogs_count=5,
            price_status="suggested", photos_count=0,
        )
        query = SimpleNamespace(
            message=SimpleNamespace(chat_id=1, message_id=5),
            edit_message_text=mock.AsyncMock(),
        )

        with mock.patch.object(db, "DB_PATH", self.db_path), \
                mock.patch("batch.B", SimpleNamespace(safe_answer=mock.AsyncMock())):
            asyncio.run(batch.on_button(
                SimpleNamespace(callback_query=query),
                SimpleNamespace(user_data={"batch_job_ids": [job_id]}),
                ["bt", "ready"],
            ))

        text = query.edit_message_text.await_args.args[0]
        self.assertIn("A-1 · 📷 0 · 2850₴", text)
        self.assertIn("✅ готові 1", text)
        labels = [
            button.text
            for row in query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertIn("✅ Застосувати ціни", labels)
        self.assertIn("🚀 Заповнити всі готові", labels)

    def test_batch_result_shows_incomplete_fields_per_article(self):
        listings = [
            {"article": "A-1", "status": "ready", "photos_count": 1, "photo_source": "own",
             "price": 2500, "price_min": 2400, "price_max": 2700, "analogs_count": 4,
             "price_status": "suggested", "title": "Ready"},
            {"article": "B-2", "status": "incomplete",
             "missing": json.dumps(["ціна", "фото"], ensure_ascii=False)},
        ]

        text = "\n".join(batch._batch_result_chunks(listings, show_ready=True))

        self.assertIn("✅ готові 1", text)
        self.assertIn("⚠ неповні 1", text)
        self.assertIn("B-2: ціна, фото", text)

    def test_fill_all_ready_selects_at_most_five_complete_listings(self):
        job_ids = []
        for index in range(6):
            article = "A-{}".format(index)
            job_ids.append(db.add_job("listing", article, status="ready", db_path=self.db_path))
            db.upsert_listing(
                article, "shafa", "ready", "Title", 2500, self.db_path,
                photos_count=1,
            )
        incomplete_job = db.add_job("listing", "MISSING", status="ready", db_path=self.db_path)
        job_ids.append(incomplete_job)
        db.upsert_listing("MISSING", "shafa", "incomplete", "Title", None, self.db_path)
        shafa_module = SimpleNamespace(playwright_ok=mock.Mock(return_value=True))
        query = SimpleNamespace(
            data="bt:fill",
            message=SimpleNamespace(chat_id=1, message_id=5),
            edit_message_text=mock.AsyncMock(),
        )

        with mock.patch.object(db, "DB_PATH", self.db_path), \
                mock.patch("batch._shafa_module", return_value=shafa_module), \
                mock.patch("batch._start_shafa_batch", return_value=True) as start_batch, \
                mock.patch("batch.B", SimpleNamespace(safe_answer=mock.AsyncMock())):
            asyncio.run(batch.on_button(
                SimpleNamespace(callback_query=query),
                SimpleNamespace(user_data={"batch_job_ids": job_ids}),
                ["bt", "fill"],
            ))

        records = start_batch.call_args.args[0]
        self.assertEqual(len(records), 5)
        self.assertEqual([item["article"] for item in records], ["A-0", "A-1", "A-2", "A-3", "A-4"])
        self.assertNotIn("MISSING", [item["article"] for item in records])
        self.assertIn("5 оголошень", query.edit_message_text.await_args.args[0])

    def test_fill_more_selects_the_next_ready_listings(self):
        job_ids = []
        articles = ["A-{}".format(index) for index in range(7)]
        for article in articles:
            job_ids.append(db.add_job("listing", article, status="ready", db_path=self.db_path))
            db.upsert_listing(
                article, "shafa", "ready", "Title", 2500, self.db_path,
                photos_count=1,
            )
        shafa_module = SimpleNamespace(playwright_ok=mock.Mock(return_value=True))
        active_session = {
            "thread": SimpleNamespace(is_alive=lambda: True),
            "pending": set(articles[:5]),
        }
        query = SimpleNamespace(
            data="bt:more",
            message=SimpleNamespace(chat_id=1, message_id=5),
            edit_message_text=mock.AsyncMock(),
        )

        with mock.patch.object(db, "DB_PATH", self.db_path), \
                mock.patch.object(batch, "_SHAFA_BATCH_SESSION", active_session), \
                mock.patch("batch._shafa_module", return_value=shafa_module), \
                mock.patch("batch._start_shafa_batch", return_value=True) as start_batch, \
                mock.patch("batch.B", SimpleNamespace(safe_answer=mock.AsyncMock())):
            asyncio.run(batch.on_button(
                SimpleNamespace(callback_query=query),
                SimpleNamespace(user_data={"batch_job_ids": job_ids}),
                ["bt", "more"],
            ))

        records = start_batch.call_args.args[0]
        self.assertEqual([item["article"] for item in records], ["A-5", "A-6"])
        self.assertIn("2 оголошень", query.edit_message_text.await_args.args[0])

    def test_shafa_batch_fills_one_mocked_page_and_marks_listing_filled(self):
        db.upsert_listing(
            "A-1", "shafa", "ready", "Stored title", 3000, self.db_path,
            photos_count=1, photo_source="own",
        )
        record = db.listings_by_articles(["A-1"], db_path=self.db_path)[0]
        runtime, bot_module, _product = self.runtime()
        runtime.make_listing.return_value = self.generated_listing()
        runtime.shafa_data.return_value = {"title": "Title", "price": None}

        def fake_fill(_page, data, report):
            report.append(("Ціна", data["price"] == 3000, ""))

        shafa_module = SimpleNamespace(
            _open_add_form=mock.Mock(),
            _wait_for_form=mock.Mock(return_value=True),
            fill_form=mock.Mock(side_effect=fake_fill),
        )
        status_callback = mock.Mock()
        with mock.patch.object(db, "DB_PATH", self.db_path), \
                mock.patch("batch._required_shafa_fields", return_value=["Доставка"]):
            report, required = batch._fill_shafa_page(
                record, object(), runtime, bot_module, shafa_module, status_callback,
            )

        self.assertEqual(report, [("Ціна", True, "")])
        self.assertEqual(required, ["Доставка"])
        self.assertEqual(
            db.listings_by_articles(["A-1"], db_path=self.db_path)[0]["status"],
            "filled",
        )
        self.assertEqual(runtime.shafa_data.call_args.args[0]["price"], 3000)

    def test_rate_limit_retries_three_times_then_marks_job_error(self):
        db.add_job("listing", "A-1", status="queued", db_path=self.db_path)
        runtime, bot_module, _ = self.runtime()
        calls = []

        class RateLimitError(Exception):
            code = 429

        def rate_limited(*args, **kwargs):
            calls.append(1)
            raise RateLimitError("rate limited")

        with mock.patch("batch._runtime", return_value=(runtime, bot_module)), \
                mock.patch("batch.GEMINI_REQUEST_INTERVAL", 0), \
                mock.patch("batch.RETRY_DELAY_SECONDS", 0):
            result = asyncio.run(batch.process_jobs(
                db_path=self.db_path,
                listing_generator=rate_limited,
            ))

        self.assertEqual(result, {"ready": 0, "incomplete": 0, "error": 1})
        self.assertEqual(len(calls), 4)
        job = db.jobs_by_status("error", db_path=self.db_path)[0]
        self.assertEqual(job["error"], "rate limited")

    def test_process_never_exceeds_two_concurrent_generations(self):
        for article in ("A-1", "B-2", "C-3", "D-4"):
            db.add_job("listing", article, status="queued", db_path=self.db_path)
        runtime, bot_module, _ = self.runtime()
        runtime.find_candidates.side_effect = lambda article: (
            [{"article": article, "model": "Test model", "rows": []}],
            False,
        )
        runtime.build_product.side_effect = lambda group: {
            "article": group["article"],
            "model": "Test model",
            "sizes": ["38"],
            "buy_min": 0,
            "buy_max": 0,
        }
        active = 0
        maximum = 0
        lock = threading.Lock()

        def generate(*args, **kwargs):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            return self.generated_listing("Generated")

        with mock.patch("batch._runtime", return_value=(runtime, bot_module)), \
                mock.patch("batch.GEMINI_REQUEST_INTERVAL", 0):
            result = asyncio.run(batch.process_jobs(
                db_path=self.db_path,
                listing_generator=generate,
                max_concurrent=10,
            ))

        self.assertEqual(result, {"ready": 4, "incomplete": 0, "error": 0})
        self.assertEqual(maximum, 2)


if __name__ == "__main__":
    unittest.main()
