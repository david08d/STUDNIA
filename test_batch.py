import asyncio
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import batch
import bot
import db


class BatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "batch.db"
        db.init_db(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def runtime(self, article="A-1"):
        group = {"article": article, "model": "Test model", "rows": []}
        product = {"article": article, "model": "Test model", "sizes": [], "buy_min": 0, "buy_max": 0}
        ads = SimpleNamespace(
            find_candidates=mock.Mock(return_value=([group], False)),
            build_product=mock.Mock(return_value=product),
            saved_photos=mock.Mock(return_value=["ads/A-1/01.jpg"]),
            ai_cache_last_box=mock.Mock(return_value="with"),
            make_listing=mock.Mock(),
        )
        bot_module = SimpleNamespace(norm_article=lambda value: str(value).replace("-", "").lower())
        return ads, bot_module, product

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
        generator = mock.Mock(return_value={"title": "Generated title"})

        with mock.patch("batch._runtime", return_value=(runtime, bot_module)), \
                mock.patch("batch.GEMINI_REQUEST_INTERVAL", 0):
            result = asyncio.run(batch.process_jobs(
                db_path=self.db_path,
                listing_generator=generator,
            ))

        self.assertEqual(result, {"ready": 1, "error": 0})
        generator.assert_called_once_with(
            product, "with", ["ads/A-1/01.jpg"], reuse_saved=True,
        )
        job = db.jobs_by_status("ready", db_path=self.db_path)[0]
        self.assertEqual(job["article"], "A-1")
        with db._connect(self.db_path) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT platform, status, title, price FROM listings"
                ).fetchone(),
                ("shafa", "ready", "Generated title", None),
            )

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

        self.assertEqual(result, {"ready": 0, "error": 1})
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
            "sizes": [],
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
            return {"title": "Generated"}

        with mock.patch("batch._runtime", return_value=(runtime, bot_module)), \
                mock.patch("batch.GEMINI_REQUEST_INTERVAL", 0):
            result = asyncio.run(batch.process_jobs(
                db_path=self.db_path,
                listing_generator=generate,
                max_concurrent=10,
            ))

        self.assertEqual(result, {"ready": 4, "error": 0})
        self.assertEqual(maximum, 2)


if __name__ == "__main__":
    unittest.main()
