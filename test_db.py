import sqlite3
from contextlib import closing
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import db


class DatabaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        db.init_db(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_upsert_listing_updates_existing_platform_listing(self):
        db.upsert_listing(
            "A-1", "market", "draft", "First title", 100, self.db_path,
            photo_source="own",
        )
        db.upsert_listing(
            "A-1", "market", "active", "Updated title", 125, self.db_path,
            photo_source="web",
        )

        with closing(sqlite3.connect(str(self.db_path))) as connection:
            rows = connection.execute(
                "SELECT article, platform, status, title, price, photo_source FROM listings"
            ).fetchall()
        self.assertEqual(rows, [("A-1", "market", "active", "Updated title", 125.0, "web")])

    def test_jobs_can_be_added_updated_and_filtered(self):
        job_id = db.add_job("publish", "A-1", db_path=self.db_path)
        db.set_job_status(job_id, "failed", "Unavailable", db_path=self.db_path)

        failed = db.jobs_by_status("failed", self.db_path)
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["id"], job_id)
        self.assertEqual(failed[0]["error"], "Unavailable")
        self.assertTrue(failed[0]["created_at"])
        self.assertTrue(failed[0]["updated_at"])
        self.assertEqual(db.jobs_by_status("pending", self.db_path), [])

    def test_init_db_adds_new_listing_columns_to_existing_database(self):
        old_db_path = Path(self.tmp.name) / "old.db"
        with closing(sqlite3.connect(str(old_db_path))) as connection:
            connection.execute(
                """
                CREATE TABLE listings (
                    article TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    status TEXT,
                    title TEXT,
                    price REAL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (article, platform)
                )
                """
            )
            connection.execute(
                "INSERT INTO listings VALUES (?, ?, ?, ?, ?, ?)",
                ("A-1", "shafa", "ready", "Title", None, "2026-01-01"),
            )
            connection.commit()

        db.init_db(old_db_path)
        listing = db.oldest_listing(db_path=old_db_path)

        self.assertEqual(listing["article"], "A-1")
        self.assertEqual(listing["price_status"], "pending")
        self.assertEqual(listing["photos_count"], 0)
        self.assertIsNone(listing["photo_source"])
        self.assertIsNone(listing["missing"])

    def test_market_price_cache_expires_after_seven_days(self):
        db.upsert_market_price(
            "A-1", 3000, 2500, 3500, 5, "opensearch",
            db_path=self.db_path,
            updated_at=datetime.now(timezone.utc) - timedelta(days=6),
        )
        self.assertIsNotNone(db.get_market_price("A-1", db_path=self.db_path))

        db.upsert_market_price(
            "A-1", 3000, 2500, 3500, 5, "opensearch",
            db_path=self.db_path,
            updated_at=datetime.now(timezone.utc) - timedelta(days=8),
        )
        self.assertIsNone(db.get_market_price("A-1", db_path=self.db_path))

    def test_backup_copies_database_into_backup_directory(self):
        db.upsert_listing("A-1", "market", "active", "Title", 100, self.db_path)
        backup_dir = Path(self.tmp.name) / "backups"

        backup_path = db.backup_db(self.db_path, backup_dir)

        self.assertTrue(backup_path.is_file())
        self.assertEqual(backup_path.parent, backup_dir)
        self.assertRegex(backup_path.name, r"^sklad_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.db$")
        with closing(sqlite3.connect(str(backup_path))) as connection:
            self.assertEqual(
                connection.execute("SELECT title FROM listings").fetchone(),
                ("Title",),
            )


if __name__ == "__main__":
    unittest.main()
