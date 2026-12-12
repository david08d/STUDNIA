"""Збережені звіти (підбір моделей, вигідні моделі) та кеш характеристик моделей у sklad.db.

Навіщо: звіт не треба рахувати вдруге, а з готового звіту можна одразу поставити оголошення в чергу.
Окремі таблиці створюються самі (CREATE TABLE IF NOT EXISTS), db.py змінювати не треба.
"""
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

DB_PATH = Path(__file__).with_name("sklad.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    request TEXT NOT NULL DEFAULT '',
    request_key TEXT NOT NULL DEFAULT '',
    params TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reports_lookup ON reports(kind, request_key, created_at);
CREATE TABLE IF NOT EXISTS report_items (
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    pos INTEGER NOT NULL,
    article TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (report_id, pos)
);
CREATE TABLE IF NOT EXISTS model_attrs (
    article TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def request_key(text):
    """Той самий запит у різному записі дає однаковий ключ."""
    return " ".join(re.sub(r"[^\w\s.]", " ", str(text).lower()).split())


@contextmanager
def _connect(path):
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        with con:
            con.executescript(SCHEMA)
            yield con
    finally:
        con.close()


def save_report(kind, title, request, rows, params=None, path=DB_PATH):
    """rows: список словників; у кожному обов'язково article. Повертає id звіту."""
    with _connect(path) as con:
        cur = con.execute(
            "INSERT INTO reports(kind, title, request, request_key, params, created_at) VALUES (?,?,?,?,?,?)",
            (kind, title, request, request_key(request), json.dumps(params or {}, ensure_ascii=False), _now()))
        rid = cur.lastrowid
        con.executemany(
            "INSERT INTO report_items(report_id, pos, article, model, data) VALUES (?,?,?,?,?)",
            [(rid, i, str(r["article"]), str(r.get("model") or ""), json.dumps(r, ensure_ascii=False))
             for i, r in enumerate(rows)])
        return rid


def get_report(report_id, path=DB_PATH):
    with _connect(path) as con:
        head = con.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
        if head is None:
            return None
        items = con.execute("SELECT data FROM report_items WHERE report_id=? ORDER BY pos", (report_id,)).fetchall()
        out = dict(head)
        out["params"] = json.loads(out["params"] or "{}")
        out["rows"] = [json.loads(i["data"]) for i in items]
        return out


def list_reports(limit=10, kind=None, path=DB_PATH):
    q = ("SELECT r.id, r.kind, r.title, r.request, r.created_at, "
         "(SELECT COUNT(*) FROM report_items i WHERE i.report_id = r.id) AS n FROM reports r")
    args = []
    if kind:
        q += " WHERE r.kind=?"
        args.append(kind)
    q += " ORDER BY r.id DESC LIMIT ?"
    with _connect(path) as con:
        return [dict(r) for r in con.execute(q, (*args, limit))]


def find_recent(kind, request, max_age_hours=24, path=DB_PATH):
    """Свіжий звіт на такий самий запит (щоб не рахувати двічі). Повертає id або None."""
    since = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat(timespec="seconds")
    with _connect(path) as con:
        row = con.execute("SELECT id FROM reports WHERE kind=? AND request_key=? AND created_at>=? "
                          "ORDER BY id DESC LIMIT 1", (kind, request_key(request), since)).fetchone()
        return row["id"] if row else None


def delete_report(report_id, path=DB_PATH):
    with _connect(path) as con:
        return con.execute("DELETE FROM reports WHERE id=?", (report_id,)).rowcount > 0


# ---------------------------------------------------------------- характеристики моделей (кеш відповідей ШІ)

def get_attrs(article, version, path=DB_PATH):
    with _connect(path) as con:
        row = con.execute("SELECT data FROM model_attrs WHERE article=? AND version=?", (article, version)).fetchone()
        return json.loads(row["data"]) if row else None


def put_attrs(article, version, data, path=DB_PATH):
    with _connect(path) as con:
        con.execute("INSERT INTO model_attrs(article, version, data, updated_at) VALUES (?,?,?,?) "
                    "ON CONFLICT(article) DO UPDATE SET version=excluded.version, data=excluded.data, "
                    "updated_at=excluded.updated_at", (article, version, json.dumps(data, ensure_ascii=False), _now()))
