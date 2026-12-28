"""SQLite tárolás: blokkok, tételek (vásárlások), termékek és készlet."""
import math
import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path

DB_PATH = Path(__import__("os").environ.get("DATA_DIR", "/data")) / "raktar.db"
_UNSET = object()  # "nem változik" jelölő a részleges frissítéshez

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
CREATE TABLE IF NOT EXISTS locations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS product_aliases (
    key TEXT PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE
);
"""

DEFAULT_LOCATIONS = ["Spájz", "Hűtő", "Mélyhűtő"]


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
    if "note" not in cols:
        conn.execute("ALTER TABLE products ADD COLUMN note TEXT")
        conn.commit()
    if "location_id" not in cols:
        # első alkalommal: a hely-oszlop és az alap helyek létrejönnek; később a felhasználó bővítheti
        conn.execute("ALTER TABLE products ADD COLUMN location_id INTEGER REFERENCES locations(id)")
        conn.executemany("INSERT OR IGNORE INTO locations (name) VALUES (?)", [(n,) for n in DEFAULT_LOCATIONS])
        conn.commit()
    if "min_stock" not in cols:
        # minimum készlet: ez alá esve a tétel a bevásárlólistára kerül (0 = nincs lista)
        conn.execute("ALTER TABLE products ADD COLUMN min_stock REAL NOT NULL DEFAULT 0")
        conn.commit()
    if "expires_on" not in cols:
        # a legkorábbi lejárat a készletre (ISO dátum)
        conn.execute("ALTER TABLE products ADD COLUMN expires_on TEXT")
        conn.commit()
    if "todo_stock" not in cols:
        # a teendő-listára küldéskor a készlet értéke; amíg nem változik, a tétel nem jelenik meg újra
        conn.execute("ALTER TABLE products ADD COLUMN todo_stock REAL")
        conn.commit()
    if "ean" not in cols:
        # vonalkód: a legközelebbi fotó már ismert terméket talál
        conn.execute("ALTER TABLE products ADD COLUMN ean TEXT")
        conn.commit()
    rcpt_cols = {r[1] for r in conn.execute("PRAGMA table_info(receipts)")}
    if "raw_text" not in rcpt_cols:
        # a feldolgozott blokk eredeti szövege: később újra feldolgozható a javított parserrel
        conn.execute("ALTER TABLE receipts ADD COLUMN raw_text TEXT")
        conn.commit()
    prod_cols = {r[1] for r in conn.execute("PRAGMA table_info(products)")}
    if "icon" not in prod_cols:
        # kézzel megadott emodzsi; üres = automatikus felismerés a névből
        conn.execute("ALTER TABLE products ADD COLUMN icon TEXT")
        conn.commit()
    if "image_file" not in rcpt_cols:
        # a blokk eredeti fotójának fájlneve (a DATA_DIR/receipt_images mappában)
        conn.execute("ALTER TABLE receipts ADD COLUMN image_file TEXT")
        conn.commit()
    loc_cols = {r[1] for r in conn.execute("PRAGMA table_info(locations)")}
    if "shelf_days" not in loc_cols:
        # a hely eltarthatósága napokban; az alap helyekre tipikus értékek
        conn.execute("ALTER TABLE locations ADD COLUMN shelf_days INTEGER")
        conn.executemany("UPDATE locations SET shelf_days = ? WHERE name = ?", [(7, "Hűtő"), (180, "Mélyhűtő")])
        conn.commit()
    prod_cols = {r[1] for r in conn.execute("PRAGMA table_info(products)")}
    if "expires_src" not in prod_cols:
        # a lejárat forrása: 'estimate' (hely eltarthatóságából becsülve), 'photo' (fotóról), 'manual' (kézzel);
        # a régi, ismeretlen eredetű dátum NULL marad
        conn.execute("ALTER TABLE products ADD COLUMN expires_src TEXT")
        # a régi becsült dátumok felismerése: lejárat = egy vásárlás dátuma + a hely eltarthatósága
        conn.execute(
            "UPDATE products SET expires_src = 'estimate' WHERE expires_on IS NOT NULL AND id IN ("
            " SELECT p.id FROM products p JOIN locations l ON l.id = p.location_id"
            " JOIN purchases pu ON pu.product_id = p.id"
            " WHERE l.shelf_days > 0 AND p.expires_on = date(pu.purchase_date, '+' || l.shelf_days || ' days'))"
        )
        conn.commit()
    return conn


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


def _canon(key: str) -> str:
    """Csak betűk és számok, nagybetűvel: a szóköz és az írásjel eltérése ne számítson."""
    return "".join(ch for ch in key.upper() if ch.isalnum())


def resolve_product(conn, key: str):
    """Melyik meglévő termékhez tartozik a blokk-név. Sorrend: pontos kulcs, mentett alias,
    majd az írásjel nélküli alak. Egyértelmű találatot aliasként megjegyez, így legközelebb
    már pontosan egyezik. Ha nincs vagy több is lehet, None (új termék lesz)."""
    row = conn.execute("SELECT id FROM products WHERE key = ?", (key,)).fetchone()
    if row:
        return row["id"]
    row = conn.execute("SELECT product_id FROM product_aliases WHERE key = ?", (key,)).fetchone()
    if row:
        return row["product_id"]
    canon = _canon(key)
    if not canon:
        return None
    found = set()
    for r in conn.execute("SELECT id, key FROM products"):
        if _canon(r["key"]) == canon:
            found.add(r["id"])
    for r in conn.execute("SELECT product_id, key FROM product_aliases"):
        if _canon(r["key"]) == canon:
            found.add(r["product_id"])
    if len(found) != 1:
        return None
    product_id = found.pop()
    conn.execute("INSERT OR IGNORE INTO product_aliases (key, product_id) VALUES (?, ?)", (key, product_id))
    return product_id


def _apply_expiry(conn, product_id: int, prev, purchase_date: str) -> None:
    """Becsült lejárat a hely eltarthatósága alapján (ha a helyhez van beállítva), forrás: 'estimate'.
    Ha még van készlet és a dátum fotóról vagy kézzel jött, a becslés nem írja felül.
    Ha van készlet és a dátum eredete ismeretlen (régi adat), szintén nem íródik felül.
    Ha van készlet és becsült a dátum, a hamarabbi marad."""
    if prev is None or prev["location_id"] is None:
        return
    loc = conn.execute("SELECT shelf_days FROM locations WHERE id = ?", (prev["location_id"],)).fetchone()
    if not loc or not loc["shelf_days"]:
        return
    try:
        base = date.fromisoformat(purchase_date)
    except (TypeError, ValueError):
        return
    new_exp = (base + timedelta(days=loc["shelf_days"])).isoformat()
    old = prev["expires_on"]
    src = prev["expires_src"]
    if prev["stock"] > 0 and old and src in ("photo", "manual", None):
        return
    final = new_exp if (prev["stock"] <= 0 or not old) else min(old, new_exp)
    conn.execute("UPDATE products SET expires_on = ?, expires_src = 'estimate' WHERE id = ?", (final, product_id))


def add_receipt(conn, parsed: dict, raw_text: str | None = None, commit: bool = True,
                image_file: str | None = None) -> int:
    today = date.today().isoformat()
    cur = conn.execute(
        "INSERT INTO receipts (receipt_date, total, basket_discount, raw_text, image_file) VALUES (?, ?, ?, ?, ?)",
        (parsed["date"] or today, parsed["total"], parsed["basket_discounts"], raw_text, image_file),
    )
    receipt_id = cur.lastrowid
    purchase_date = parsed["date"] or today

    for it in parsed["items"]:
        if it["deposit"]:
            continue
        product_id = resolve_product(conn, it["key"])
        if product_id is None:
            cur = conn.execute(
                "INSERT INTO products (key, name, unit, stock) VALUES (?, ?, ?, 0)",
                (it["key"], it["name"], it["unit"]),
            )
            product_id = cur.lastrowid
        conn.execute(
            "INSERT INTO purchases (receipt_id, product_id, qty, unit, unit_price, total, purchase_date)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (receipt_id, product_id, it["qty"], it["unit"], it["unit_price"], it["net"], purchase_date),
        )
        prev = conn.execute(
            "SELECT stock, expires_on, expires_src, location_id FROM products WHERE id = ?", (product_id,)
        ).fetchone()
        conn.execute("UPDATE products SET stock = stock + ? WHERE id = ?", (it["qty"], product_id))
        _apply_expiry(conn, product_id, prev, purchase_date)

    if commit:
        conn.commit()
    return receipt_id


def delete_receipt(conn, receipt_id: int, commit: bool = True) -> bool:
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
    if commit:
        conn.commit()
    return True


def delete_purchase(conn, purchase_id: int) -> bool:
    """Egyetlen rosszul felvett tétel visszavonása: a készletből levonja a mennyiséget."""
    row = conn.execute("SELECT product_id, qty FROM purchases WHERE id = ?", (purchase_id,)).fetchone()
    if row is None:
        return False
    conn.execute("UPDATE products SET stock = MAX(0, stock - ?) WHERE id = ?", (row["qty"], row["product_id"]))
    conn.execute("DELETE FROM purchases WHERE id = ?", (purchase_id,))
    conn.commit()
    return True


def reprocess_receipt(conn, receipt_id: int, parsed: dict, raw_text: str) -> int:
    """A blokk újra feldolgozása: a régi tételek visszavonása és az új beolvasás
    egy tranzakcióban. Így nem marad félig feldolgozott állapot, és nincs duplikáció."""
    try:
        # a képnevet a törlés előtt kell kiolvasni, különben elvész
        image = get_receipt_image(conn, receipt_id)
        if not delete_receipt(conn, receipt_id, commit=False):
            raise ValueError("Nincs ilyen blokk.")
        new_id = add_receipt(conn, parsed, raw_text=raw_text, commit=False, image_file=image)
        conn.commit()
        return new_id
    except Exception:
        conn.rollback()
        raise


def get_receipt_text(conn, receipt_id: int) -> str | None:
    row = conn.execute("SELECT raw_text FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
    return row["raw_text"] if row else None


def get_receipt(conn, receipt_id: int):
    """A blokk fejléce és a tételei (a termék nevével), a részletes nézethez."""
    head = conn.execute(
        "SELECT id, receipt_date, total, image_file IS NOT NULL AS has_image FROM receipts WHERE id = ?",
        (receipt_id,),
    ).fetchone()
    if head is None:
        return None
    lines = [dict(r) for r in conn.execute(
        "SELECT p.id, p.product_id, pr.name, p.qty, p.unit, p.unit_price, p.total"
        " FROM purchases p JOIN products pr ON pr.id = p.product_id"
        " WHERE p.receipt_id = ? ORDER BY p.id",
        (receipt_id,),
    ).fetchall()]
    return {**dict(head), "purchases": lines}


def get_receipt_image(conn, receipt_id: int) -> str | None:
    row = conn.execute("SELECT image_file FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
    return row["image_file"] if row else None


def list_receipts(conn):
    return [dict(r) for r in conn.execute(
        "SELECT r.id, r.receipt_date, r.total, COUNT(p.id) AS items,"
        " r.raw_text IS NOT NULL AS has_text, r.image_file IS NOT NULL AS has_image"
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
    for p in conn.execute(
        "SELECT p.*, l.name AS location_name FROM products p"
        " LEFT JOIN locations l ON l.id = p.location_id ORDER BY p.name"
    ).fetchall():
        hist = product_history(conn, p["id"])
        last = hist[-1]["unit_price"] if hist else None
        prev = hist[-2]["unit_price"] if len(hist) > 1 else None
        change = None
        if last is not None and prev:
            change = round((last - prev) / prev * 100, 1)
        exp = p["expires_on"]
        days_left = (date.fromisoformat(exp) - date.today()).days if exp else None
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
            "note": p["note"],
            "min_stock": p["min_stock"],
            "expires_on": exp,
            "days_left": days_left,
            "location_id": p["location_id"],
            "location": p["location_name"],
            "icon": p["icon"],
            "expires_src": p["expires_src"],
        })
    return products


def consume(conn, product_id: int, amount: float) -> float:
    conn.execute(
        "UPDATE products SET stock = MAX(0, stock - ?) WHERE id = ?", (amount, product_id)
    )
    conn.commit()
    row = conn.execute("SELECT stock FROM products WHERE id = ?", (product_id,)).fetchone()
    return row["stock"] if row else 0.0


def update_product(conn, product_id: int, name=None, unit=None, stock=None, note=None, min_stock=None,
                   expires_on=_UNSET, icon=_UNSET, expires_src: str | None = None) -> None:
    """Név, egység, készlet, megjegyzés és minimum készlet javítása. A kulcs (a blokkokból jövő név)
    nem változik, így a következő blokkok továbbra is ugyanahhoz a termékhez kerülnek."""
    fields, values = [], []
    if icon is not _UNSET:
        fields.append("icon = ?"); values.append(icon)
    if name is not None:
        fields.append("name = ?"); values.append(name)
    if unit is not None:
        fields.append("unit = ?"); values.append(unit)
    if stock is not None:
        fields.append("stock = ?"); values.append(stock)
    if note is not None:
        fields.append("note = ?"); values.append(note)
    if min_stock is not None:
        fields.append("min_stock = ?"); values.append(min_stock)
    if expires_on is not _UNSET:
        fields.append("expires_on = ?"); values.append(expires_on)
        # kézzel vagy fotóról megadott dátum; törlésnél nincs forrás
        fields.append("expires_src = ?"); values.append((expires_src or "manual") if expires_on else None)
    if fields:
        conn.execute(f"UPDATE products SET {', '.join(fields)} WHERE id = ?", (*values, product_id))
        if name is not None:
            # az új nevet is megjegyezzük, hogy a blokkokban ez a név is ugyanehhez a termékhez kerüljön
            alias = re.sub(r"\s+", " ", name.strip()).upper()
            if alias:
                conn.execute(
                    "INSERT OR IGNORE INTO product_aliases (key, product_id) VALUES (?, ?)",
                    (alias, product_id),
                )
        conn.commit()


def list_purchases(conn, product_id: int):
    return [dict(r) for r in conn.execute(
        "SELECT p.id, p.purchase_date AS date, p.qty, p.unit, p.unit_price, p.total, r.id AS receipt_id"
        " FROM purchases p JOIN receipts r ON r.id = p.receipt_id"
        " WHERE p.product_id = ? ORDER BY p.purchase_date, p.id",
        (product_id,),
    ).fetchall()]


def update_purchase(conn, purchase_id: int, qty=None, unit_price=None) -> bool:
    """Egy vásárlási sor javítása. A készletet a mennyiség változásával együtt módosítjuk,
    így a blokk törlése később is helyesen vonja vissza."""
    row = conn.execute("SELECT * FROM purchases WHERE id = ?", (purchase_id,)).fetchone()
    if row is None:
        return False
    new_qty = row["qty"] if qty is None else qty
    new_price = row["unit_price"] if unit_price is None else unit_price
    conn.execute(
        "UPDATE purchases SET qty = ?, unit_price = ?, total = ? WHERE id = ?",
        (new_qty, new_price, round(new_qty * new_price, 2), purchase_id),
    )
    conn.execute(
        "UPDATE products SET stock = MAX(0, stock + ?) WHERE id = ?",
        (new_qty - row["qty"], row["product_id"]),
    )
    conn.commit()
    return True


def list_locations(conn):
    return [dict(r) for r in conn.execute(
        "SELECT l.id, l.name, l.shelf_days, COUNT(p.id) AS products FROM locations l"
        " LEFT JOIN products p ON p.location_id = l.id GROUP BY l.id ORDER BY l.name COLLATE NOCASE"
    ).fetchall()]


def set_location_shelf(conn, location_id: int, days: int | None) -> bool:
    cur = conn.execute("UPDATE locations SET shelf_days = ? WHERE id = ?", (days, location_id))
    conn.commit()
    return cur.rowcount > 0


def expiring_products(conn, days: int = 7):
    """Készleten lévő termékek, amelyek lejárata a következő `days` napon belül van (vagy lejárt)."""
    limit = (date.today() + timedelta(days=days)).isoformat()
    out = []
    for r in conn.execute(
        "SELECT p.name, p.unit, p.stock, p.expires_on, l.name AS location FROM products p"
        " LEFT JOIN locations l ON l.id = p.location_id"
        " WHERE p.expires_on IS NOT NULL AND p.stock > 0 AND p.expires_on <= ? ORDER BY p.expires_on",
        (limit,),
    ).fetchall():
        out.append({
            "name": r["name"], "unit": r["unit"], "stock": round(r["stock"], 3),
            "expires_on": r["expires_on"],
            "days_left": (date.fromisoformat(r["expires_on"]) - date.today()).days,
            "location": r["location"],
        })
    return out


def stats(conn) -> dict:
    """Havi költés, az utolsó 90 nap legnagyobb ármozgásai és a hamarosan lejáró tételek."""
    monthly = [dict(r) for r in conn.execute(
        "SELECT substr(purchase_date, 1, 7) AS month, ROUND(SUM(total)) AS total, COUNT(*) AS items"
        " FROM purchases WHERE purchase_date IS NOT NULL GROUP BY month ORDER BY month DESC LIMIT 12"
    ).fetchall()]
    cutoff = (date.today() - timedelta(days=90)).isoformat()
    series: dict[int, list] = {}
    names: dict[int, str] = {}
    for r in conn.execute(
        "SELECT pu.product_id, pr.name, pu.unit_price FROM purchases pu"
        " JOIN products pr ON pr.id = pu.product_id"
        " WHERE pu.purchase_date >= ? ORDER BY pu.purchase_date, pu.id",
        (cutoff,),
    ).fetchall():
        series.setdefault(r["product_id"], []).append(r["unit_price"])
        names[r["product_id"]] = r["name"]
    moves = []
    for pid, prices in series.items():
        if len(prices) < 2 or not prices[0]:
            continue
        pct = round((prices[-1] - prices[0]) / prices[0] * 100, 1)
        moves.append({"name": names[pid], "pct": pct, "from": round(prices[0]), "to": round(prices[-1])})
    return {
        "monthly": monthly,
        "movers_up": sorted([m for m in moves if m["pct"] > 0], key=lambda m: -m["pct"])[:5],
        "movers_down": sorted([m for m in moves if m["pct"] < 0], key=lambda m: m["pct"])[:5],
        "expiring": expiring_products(conn),
    }


def add_location(conn, name: str) -> int:
    cur = conn.execute("INSERT INTO locations (name) VALUES (?)", (name,))
    conn.commit()
    return cur.lastrowid


def delete_location(conn, location_id: int) -> bool:
    """A helyet törli; a hozzá tartozó termékek helye üres lesz, a termékek nem törlődnek."""
    if conn.execute("SELECT 1 FROM locations WHERE id = ?", (location_id,)).fetchone() is None:
        return False
    conn.execute("UPDATE products SET location_id = NULL WHERE location_id = ?", (location_id,))
    conn.execute("DELETE FROM locations WHERE id = ?", (location_id,))
    conn.commit()
    return True


def set_product_location(conn, product_id: int, location_id: int | None) -> None:
    conn.execute("UPDATE products SET location_id = ? WHERE id = ?", (location_id, product_id))
    conn.commit()


def shopping_list(conn):
    """Ami a minimum alá esett, és még nincs elküldve a teendő-listára (vagy azóta változott a készlet):
    a hiányzó mennyiség (db egész számra felfelé, kg három tizedesre)."""
    out = []
    for r in conn.execute(
        "SELECT id, name, unit, stock, min_stock FROM products"
        " WHERE min_stock > 0 AND stock < min_stock"
        " AND (todo_stock IS NULL OR todo_stock <> stock)"
        " ORDER BY name COLLATE NOCASE"
    ).fetchall():
        need = r["min_stock"] - r["stock"]
        need = math.ceil(need - 1e-9) if r["unit"] == "db" else round(need, 3)
        out.append({
            "id": r["id"], "name": r["name"], "unit": r["unit"],
            "stock": round(r["stock"], 3), "min_stock": r["min_stock"], "need": need,
        })
    return out


def match_product(conn, key: str):
    """Melyik meglévő termék felel meg a névnek, mellékhatás nélkül (kulcs, alias, írásjel nélküli alak)."""
    row = conn.execute("SELECT id FROM products WHERE key = ?", (key,)).fetchone()
    if row:
        return row["id"]
    row = conn.execute("SELECT product_id FROM product_aliases WHERE key = ?", (key,)).fetchone()
    if row:
        return row["product_id"]
    canon = _canon(key)
    if not canon:
        return None
    found = {r["id"] for r in conn.execute("SELECT id, key FROM products") if _canon(r["key"]) == canon}
    found |= {r["product_id"] for r in conn.execute("SELECT product_id, key FROM product_aliases")
              if _canon(r["key"]) == canon}
    return found.pop() if len(found) == 1 else None


def find_by_ean(conn, ean: str):
    row = conn.execute("SELECT id FROM products WHERE ean = ?", (ean,)).fetchone()
    return row["id"] if row else None


def add_stock_manual(conn, name: str, unit: str, qty: float, location_id, ean, note,
                     expires_on: str | None = None, expires_src: str | None = None) -> int:
    """Fotóról vagy kézzel felvett készlet: nincs hozzá blokk és ár, csak a készlet nő.
    Az új termék neve kulcs lesz, a meglévő terméket a név (alias, írásjel nélküli alak) alapján keresi."""
    key = re.sub(r"\s+", " ", name.strip()).upper()
    pid = match_product(conn, key)
    if pid is None:
        cur = conn.execute("INSERT INTO products (key, name, unit, stock) VALUES (?, ?, ?, 0)", (key, name, unit))
        pid = cur.lastrowid
    else:
        existing = conn.execute("SELECT unit FROM products WHERE id = ?", (pid,)).fetchone()
        if existing["unit"] != unit:
            conn.rollback()
            raise ValueError("A termék egysége eltér (db / kg), ezért nem vehető fel ilyen mennyiségben.")
    prev = dict(conn.execute(
        "SELECT stock, expires_on, expires_src, location_id FROM products WHERE id = ?", (pid,)
    ).fetchone())
    conn.execute("UPDATE products SET stock = stock + ? WHERE id = ?", (qty, pid))
    if location_id is not None:
        conn.execute("UPDATE products SET location_id = ? WHERE id = ?", (location_id, pid))
        prev["location_id"] = location_id
    _apply_expiry(conn, pid, prev, date.today().isoformat())
    if expires_on:
        # a fotóról felismert, majd a felhasználó által megerősített dátum felülírja a becslést
        conn.execute("UPDATE products SET expires_on = ?, expires_src = ? WHERE id = ?",
                     (expires_on, expires_src or "manual", pid))
    if ean:
        conn.execute("UPDATE products SET ean = ? WHERE id = ?", (ean, pid))
    if note:
        conn.execute("UPDATE products SET note = ? WHERE id = ?", (note, pid))
    conn.commit()
    return pid


def mark_todo_sent(conn, product_ids: list[int]) -> None:
    """A teendő-listára küldött termékek készletét rögzíti: amíg az nem változik, nem kerülnek újra a listára."""
    for pid in product_ids:
        conn.execute("UPDATE products SET todo_stock = stock WHERE id = ?", (pid,))
    conn.commit()


def merge_products(conn, source_id: int, target_id: int) -> None:
    """A forrás-termék vásárlásai, aliasai és készlete a célhoz kerülnek, a forrás törlődik.
    A forrás neve és blokk-kulcsa aliasként megmarad, így a régi nevű blokkok is a célhoz kerülnek."""
    if source_id == target_id:
        raise ValueError("Ugyanazt a terméket nem lehet önmagával összevonni.")
    src = get_product(conn, source_id)
    tgt = get_product(conn, target_id)
    if not src or not tgt:
        raise LookupError("Nincs ilyen termék.")
    if src["unit"] != tgt["unit"]:
        raise ValueError("Eltérő egység (db / kg), ezért nem vonható össze.")
    conn.execute("UPDATE purchases SET product_id = ? WHERE product_id = ?", (target_id, source_id))
    conn.execute("UPDATE product_aliases SET product_id = ? WHERE product_id = ?", (target_id, source_id))
    for alias in {src["key"], re.sub(r"\s+", " ", src["name"].strip()).upper()}:
        conn.execute("INSERT OR IGNORE INTO product_aliases (key, product_id) VALUES (?, ?)", (alias, target_id))
    location_id = tgt["location_id"] if tgt["location_id"] is not None else src["location_id"]
    note = tgt["note"] or src["note"]
    conn.execute(
        "UPDATE products SET stock = stock + ?, location_id = ?, note = ?, min_stock = MAX(min_stock, ?)"
        " WHERE id = ?",
        (src["stock"], location_id, note, src["min_stock"], target_id),
    )
    conn.execute("DELETE FROM products WHERE id = ?", (source_id,))
    conn.commit()
