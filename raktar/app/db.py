"""SQLite tárolás: blokkok, tételek (vásárlások), termékek és készlet."""
import sqlite3
from datetime import date
from pathlib import Path

DB_PATH = Path(__import__("os").environ.get("DATA_DIR", "/data")) / "raktar.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_date TEXT,
    total INTEGER,
    basket_discount INTEGER DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    unit TEXT NOT NULL DEFAULT 'db',
    stock REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS purchases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id INTEGER NOT NULL REFERENCES receipts(id) ON DELETE CASCADE,
    product_id INTEGER NOT NULL REFERENCES products(id),
    qty REAL NOT NULL,
    unit TEXT NOT NULL,
    unit_price REAL NOT NULL,
    total REAL NOT NULL,
    purchase_date TEXT
);
CREATE INDEX IF NOT EXISTS idx_purchases_product ON purchases(product_id, id);
"""


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(products)")}
    if "image_url" not in cols:
        conn.execute("ALTER TABLE products ADD COLUMN image_url TEXT")
        conn.execute("ALTER TABLE products ADD COLUMN image_match TEXT")
        conn.commit()
    return conn


def set_image(conn, product_id: int, url: str | None, match: str | None = None):
    conn.execute(
        "UPDATE products SET image_url = ?, image_match = ? WHERE id = ?",
        (url, match, product_id),
    )
    conn.commit()


def products_without_image(conn, limit: int = 15):
    return [dict(r) for r in conn.execute(
        "SELECT id, name FROM products WHERE image_url IS NULL ORDER BY id LIMIT ?", (limit,)
    ).fetchall()]


def get_product(conn, product_id: int):
    row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    return dict(row) if row else None


def find_duplicate_receipt(conn, receipt_date, total):
    if not receipt_date or total is None:
        return None
    return conn.execute(
        "SELECT id FROM receipts WHERE receipt_date = ? AND total = ?",
        (receipt_date, total),
    ).fetchone()


def add_receipt(conn, parsed: dict) -> int:
    today = date.today().isoformat()
    cur = conn.execute(
        "INSERT INTO receipts (receipt_date, total, basket_discount) VALUES (?, ?, ?)",
        (parsed["date"] or today, parsed["total"], parsed["basket_discounts"]),
    )
    receipt_id = cur.lastrowid
    purchase_date = parsed["date"] or today

    for it in parsed["items"]:
        if it["deposit"]:
            continue
        row = conn.execute("SELECT id FROM products WHERE key = ?", (it["key"],)).fetchone()
        if row is None:
            cur = conn.execute(
                "INSERT INTO products (key, name, unit, stock) VALUES (?, ?, ?, 0)",
                (it["key"], it["name"], it["unit"]),
            )
            product_id = cur.lastrowid
        else:
            product_id = row["id"]
        conn.execute(
            "INSERT INTO purchases (receipt_id, product_id, qty, unit, unit_price, total, purchase_date)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (receipt_id, product_id, it["qty"], it["unit"], it["unit_price"], it["net"], purchase_date),
        )
        conn.execute("UPDATE products SET stock = stock + ? WHERE id = ?", (it["qty"], product_id))

    conn.commit()
    return receipt_id


def delete_receipt(conn, receipt_id: int) -> bool:
    rows = conn.execute(
        "SELECT product_id, qty FROM purchases WHERE receipt_id = ?", (receipt_id,)
    ).fetchall()
    if conn.execute("SELECT 1 FROM receipts WHERE id = ?", (receipt_id,)).fetchone() is None:
        return False
    for r in rows:
        conn.execute(
            "UPDATE products SET stock = MAX(0, stock - ?) WHERE id = ?", (r["qty"], r["product_id"])
        )
    conn.execute("DELETE FROM receipts WHERE id = ?", (receipt_id,))
    conn.commit()
    return True


def list_receipts(conn):
    return [dict(r) for r in conn.execute(
        "SELECT r.id, r.receipt_date, r.total, COUNT(p.id) AS items"
        " FROM receipts r LEFT JOIN purchases p ON p.receipt_id = r.id"
        " GROUP BY r.id ORDER BY r.receipt_date DESC, r.id DESC LIMIT 50"
    ).fetchall()]


def product_history(conn, product_id: int):
    return [dict(r) for r in conn.execute(
        "SELECT purchase_date AS date, unit_price, qty FROM purchases"
        " WHERE product_id = ? ORDER BY purchase_date, id",
        (product_id,),
    ).fetchall()]


def list_products(conn, alert_pct: float = 5.0):
    products = []
    for p in conn.execute("SELECT * FROM products ORDER BY name").fetchall():
        hist = product_history(conn, p["id"])
        last = hist[-1]["unit_price"] if hist else None
        prev = hist[-2]["unit_price"] if len(hist) > 1 else None
        change = None
        if last is not None and prev:
            change = round((last - prev) / prev * 100, 1)
        products.append({
            "id": p["id"],
            "name": p["name"],
            "unit": p["unit"],
            "stock": round(p["stock"], 3),
            "last_price": last,
            "prev_price": prev,
            "change_pct": change,
            "alert": change is not None and abs(change) >= alert_pct,
            "last_date": hist[-1]["date"] if hist else None,
            "history": [h["unit_price"] for h in hist[-12:]],
            "image_url": p["image_url"],
            "image_match": p["image_match"],
        })
    return products


def consume(conn, product_id: int, amount: float) -> float:
    conn.execute(
        "UPDATE products SET stock = MAX(0, stock - ?) WHERE id = ?", (amount, product_id)
    )
    conn.commit()
    row = conn.execute("SELECT stock FROM products WHERE id = ?", (product_id,)).fetchone()
    return row["stock"] if row else 0.0
