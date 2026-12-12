import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


DB_PATH = Path(__file__).with_name("sklad.db")


@contextmanager
def _connect(db_path):
    connection = sqlite3.connect(str(db_path))
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db(db_path=DB_PATH):
    with _connect(db_path) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS products (
                article TEXT PRIMARY KEY,
                model TEXT,
                supplier TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS listings (
                article TEXT NOT NULL,
                platform TEXT NOT NULL,
                status TEXT,
                title TEXT,
                price REAL,
                price_min REAL,
                price_max REAL,
                analogs_count INTEGER NOT NULL DEFAULT 0,
                price_status TEXT NOT NULL DEFAULT 'pending',
                photos_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (article, platform)
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                article TEXT,
                status TEXT NOT NULL,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(listings)").fetchall()
        }
        for name, definition in (
            ("price_min", "REAL"),
            ("price_max", "REAL"),
            ("analogs_count", "INTEGER NOT NULL DEFAULT 0"),
            ("price_status", "TEXT NOT NULL DEFAULT 'pending'"),
            ("photos_count", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in columns:
                connection.execute(
                    "ALTER TABLE listings ADD COLUMN {} {}".format(name, definition)
                )


def upsert_listing(article, platform, status, title, price, db_path=DB_PATH,
                   price_min=None, price_max=None, analogs_count=0,
                   price_status="pending", photos_count=0):
    updated_at = _now()
    with _connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO listings (
                article, platform, status, title, price, price_min, price_max,
                analogs_count, price_status, photos_count, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(article, platform) DO UPDATE SET
                status = excluded.status,
                title = excluded.title,
                price = excluded.price,
                price_min = excluded.price_min,
                price_max = excluded.price_max,
                analogs_count = excluded.analogs_count,
                price_status = excluded.price_status,
                photos_count = excluded.photos_count,
                updated_at = excluded.updated_at
            """,
            (
                article, platform, status, title, price, price_min, price_max,
                analogs_count, price_status, photos_count, updated_at,
            ),
        )


def add_job(kind, article, status="pending", error=None, db_path=DB_PATH):
    created_at = _now()
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO jobs (kind, article, status, error, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (kind, article, status, error, created_at, created_at),
        )
        return cursor.lastrowid


def set_job_status(job_id, status, error=None, db_path=DB_PATH):
    with _connect(db_path) as connection:
        cursor = connection.execute(
            "UPDATE jobs SET status = ?, error = ?, updated_at = ? WHERE id = ?",
            (status, error, _now(), job_id),
        )
        if cursor.rowcount == 0:
            raise ValueError("Job not found: {}".format(job_id))


def jobs_by_status(status, db_path=DB_PATH):
    with _connect(db_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT * FROM jobs WHERE status = ? ORDER BY id",
            (status,),
        ).fetchall()
        return [dict(row) for row in rows]


def listings_by_articles(articles, platform="shafa", db_path=DB_PATH):
    articles = list(dict.fromkeys(articles))
    if not articles:
        return []
    placeholders = ",".join("?" for _ in articles)
    with _connect(db_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT * "
            "FROM listings WHERE platform = ? AND article IN ({}) ORDER BY rowid".format(placeholders),
            [platform] + articles,
        ).fetchall()
        return [dict(row) for row in rows]


def oldest_listing(status="ready", platform="shafa", db_path=DB_PATH):
    with _connect(db_path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT * "
            "FROM listings WHERE platform = ? AND status = ? "
            "ORDER BY updated_at, rowid LIMIT 1",
            (platform, status),
        ).fetchone()
        return dict(row) if row else None


def set_listing_status(article, platform, status, expected_status=None, db_path=DB_PATH):
    query = "UPDATE listings SET status = ?, updated_at = ? WHERE article = ? AND platform = ?"
    values = [status, _now(), article, platform]
    if expected_status is not None:
        query += " AND status = ?"
        values.append(expected_status)
    with _connect(db_path) as connection:
        cursor = connection.execute(query, values)
        return cursor.rowcount > 0


def set_listing_price_status(article, platform, status, db_path=DB_PATH):
    with _connect(db_path) as connection:
        cursor = connection.execute(
            "UPDATE listings SET price_status = ? WHERE article = ? AND platform = ?",
            (status, article, platform),
        )
        return cursor.rowcount > 0


def backup_db(db_path=DB_PATH, backup_dir=None):
    db_path = Path(db_path)
    if not db_path.is_file():
        raise FileNotFoundError(str(db_path))

    if backup_dir is None:
        backup_dir = db_path.parent / "backups"
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    backup_path = backup_dir / "sklad_{}.db".format(timestamp)

    with _connect(db_path) as source, _connect(backup_path) as destination:
        source.backup(destination)
    return backup_path
