import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import urllib.error
import uuid
import urllib.request
import zipfile
from datetime import date, datetime
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask

import db
import ha
import scan
from parser import normalize_key, parse_receipt

STATIC = Path(__file__).parent / "static"
OPTIONS_FILE = Path(os.environ.get("OPTIONS_FILE", "/data/options.json"))
MAX_RESTORE_BYTES = 300 * 1024 * 1024  # adatbázis + képek
app = FastAPI(title="Raktár")


class ItemIn(BaseModel):
    name: str
    qty: float
    unit: str
    unit_price: float
    net: float  # a ténylegesen fizetett összeg, Ft
    deposit: bool = False


class ReceiptIn(BaseModel):
    text: str
    force: bool = False
    items: list[ItemIn] | None = None  # az előnézetben javított tételek; ha nincs, a parser eredménye marad
    image_id: str | None = None  # a fotó azonosítója az /api/ocr válaszából


class ConsumeIn(BaseModel):
    amount: float = 1.0


MAX_IMAGE_BYTES = 10 * 1024 * 1024


IMG_DIR = db.DB_PATH.parent / "receipt_images"
IMG_NAME_RE = re.compile(r"^[0-9a-f]{32}\.(png|jpg|jpeg|webp)$")


def _image_path(name: str) -> Path:
    if not IMG_NAME_RE.match(name or ""):
        raise HTTPException(400, "Érvénytelen képazonosító.")
    return IMG_DIR / name


@app.post("/api/ocr")
async def ocr(file: UploadFile = File(...)):
    """Képből szöveget olvas ki (Tesseract, magyar nyelv). A szöveget a felület
    megmutatja ellenőrzésre, a mentés külön lépés. A képet megőrzi, hogy a mentett
    blokk mellé hozzárendelhető legyen az eredeti fotó."""
    data = await file.read()
    if not data:
        raise HTTPException(400, "Üres fájl.")
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(413, "A kép túl nagy (max. 10 MB).")
    suffix = Path(file.filename or "kep.png").suffix.lower()
    if suffix not in (".png", ".jpg", ".jpeg", ".webp"):
        suffix = ".jpg"
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    image_id = uuid.uuid4().hex + suffix
    (IMG_DIR / image_id).write_bytes(data)
    with tempfile.NamedTemporaryFile(suffix=suffix) as tmp:
        tmp.write(data)
        tmp.flush()
        try:
            out = subprocess.run(
                ["tesseract", tmp.name, "stdout", "-l", "hun", "--psm", "6"],
                capture_output=True, text=True, timeout=90, check=True,
            )
        except subprocess.CalledProcessError as e:
            (IMG_DIR / image_id).unlink(missing_ok=True)
            raise HTTPException(500, "OCR hiba: " + (e.stderr or "ismeretlen")[:300])
        except subprocess.TimeoutExpired:
            (IMG_DIR / image_id).unlink(missing_ok=True)
            raise HTTPException(504, "Az OCR túl sokáig tartott.")
    return {"text": out.stdout, "image_id": image_id}


def _receipt_result(receipt_id: int, parsed: dict) -> dict:
    return {
        "receipt_id": receipt_id,
        "date": parsed["date"],
        "total": parsed["total"],
        "items_added": sum(1 for i in parsed["items"] if not i["deposit"]),
        "skipped": [i["name"] for i in parsed["items"] if i["deposit"]],
        "warnings": parsed["warnings"],
    }


def _apply_edits(parsed: dict, items: list[ItemIn]) -> dict:
    """Az előnézetben javított tételek a parser eredménye helyett kerülnek be."""
    edited = []
    for it in items:
        if it.qty <= 0 or it.net < 0 or it.unit_price < 0:
            raise HTTPException(400, f"Érvénytelen adat a tételnél: {it.name}")
        edited.append({
            "name": it.name.strip(),
            "key": normalize_key(it.name),
            "qty": it.qty,
            "unit": it.unit,
            "price": None,
            "unit_price": it.unit_price,
            "total": it.net,
            "discount": 0,
            "net": it.net,
            "deposit": it.deposit,
        })
    parsed = dict(parsed, items=edited)
    if not any(not i["deposit"] for i in edited):
        raise HTTPException(400, "Nincs menthető tétel.")
    total_items = sum(i["net"] for i in edited if not i["deposit"])
    if parsed["total"] and abs(total_items - parsed["total"]) > 1:
        parsed["warnings"] = parsed["warnings"] + [
            f"Az összeg nem stimmel: a tételekből {round(total_items)} Ft, a blokkon {parsed['total']} Ft."
        ]
    return parsed


@app.post("/api/receipts/preview")
def preview_receipt(body: ReceiptIn):
    """Nem ment semmit: a felismert tételeket mutatja, hogy a mentés előtt javíthatók legyenek."""
    parsed = parse_receipt(body.text)
    if not parsed["items"]:
        raise HTTPException(400, "Nem találtam tételeket a szövegben.")
    conn = db.connect()
    try:
        dup = db.find_duplicate_receipt(conn, parsed["date"], parsed["total"])
    finally:
        conn.close()
    return {
        "date": parsed["date"],
        "total": parsed["total"],
        "warnings": parsed["warnings"],
        "duplicate_id": dup["id"] if dup else None,
        "items": [
            {
                "name": i["name"],
                "qty": i["qty"],
                "unit": i["unit"],
                "unit_price": i["unit_price"],
                "net": i["net"],
                "deposit": i["deposit"],
            }
            for i in parsed["items"]
        ],
    }


@app.post("/api/receipts")
def create_receipt(body: ReceiptIn):
    parsed = parse_receipt(body.text)
    if not parsed["items"]:
        raise HTTPException(400, "Nem találtam tételeket a szövegben.")
    if body.items is not None:
        parsed = _apply_edits(parsed, body.items)
    conn = db.connect()
    try:
        dup = db.find_duplicate_receipt(conn, parsed["date"], parsed["total"])
        if dup and not body.force:
            return JSONResponse(
                status_code=409,
                content={"detail": "Ez a blokk már szerepel (ugyanaz a dátum és összeg).", "receipt_id": dup["id"]},
            )
        image_file = None
        if body.image_id:
            if not (_image_path(body.image_id)).exists():
                raise HTTPException(400, "A kép már nem elérhető, töltsd fel újra.")
            image_file = body.image_id
        receipt_id = db.add_receipt(conn, parsed, raw_text=body.text, image_file=image_file)
    finally:
        conn.close()
    return _receipt_result(receipt_id, parsed)


class ReprocessIn(BaseModel):
    text: str | None = None  # ha nincs, a tárolt eredeti szöveget használjuk
    force: bool = False


@app.post("/api/receipts/{receipt_id}/reprocess")
def reprocess(receipt_id: int, body: ReprocessIn):
    """A blokk újra feldolgozása a jelenlegi parserrel. A régi tételek visszavonódnak,
    az újak egy lépésben kerülnek be, így nincs duplikáció."""
    conn = db.connect()
    try:
        text = body.text if body.text is not None else db.get_receipt_text(conn, receipt_id)
        if text is None:
            raise HTTPException(404, "Nincs ilyen blokk.")
        if not text.strip():
            raise HTTPException(
                400, "Ehhez a blokkhoz nincs eltárolt szöveg (régebbi import). Illeszd be újra a blokkot."
            )
        parsed = parse_receipt(text)
        if not parsed["items"]:
            raise HTTPException(400, "Az újra feldolgozás nem talált tételeket, a blokk nem változott.")
        dup = db.find_duplicate_receipt(conn, parsed["date"], parsed["total"])
        if dup and dup["id"] != receipt_id and not body.force:
            return JSONResponse(
                status_code=409,
                content={"detail": "Másik blokk is ugyanezzel a dátummal és összeggel szerepel.", "receipt_id": dup["id"]},
            )
        new_id = db.reprocess_receipt(conn, receipt_id, parsed, text)
    finally:
        conn.close()
    return _receipt_result(new_id, parsed)


@app.delete("/api/purchases/{purchase_id}")
def remove_purchase(purchase_id: int):
    """Egyetlen rosszul felvett tétel visszavonása (a készletből levonódik)."""
    conn = db.connect()
    try:
        if not db.delete_purchase(conn, purchase_id):
            raise HTTPException(404, "Nincs ilyen tétel.")
        return {"ok": True}
    finally:
        conn.close()


@app.get("/api/products")
def products():
    conn = db.connect()
    try:
        return db.list_products(conn)
    finally:
        conn.close()


@app.post("/api/products/{product_id}/consume")
def consume(product_id: int, body: ConsumeIn):
    if body.amount <= 0:
        raise HTTPException(400, "A mennyiségnek pozitívnak kell lennie.")
    conn = db.connect()
    try:
        if not db.get_product(conn, product_id):
            raise HTTPException(404, "Nincs ilyen termék.")
        return {"stock": db.consume(conn, product_id, body.amount)}
    finally:
        conn.close()


@app.get("/api/shopping")
def shopping():
    conn = db.connect()
    try:
        return db.shopping_list(conn)
    finally:
        conn.close()


def _ha_todo_entity() -> str:
    try:
        return (json.loads(OPTIONS_FILE.read_text()).get("todo_entity") or "").strip()
    except (OSError, ValueError):
        return ""


class ShoppingTodoIn(BaseModel):
    items: list[str]


@app.post("/api/shopping/todo")
def shopping_to_ha():
    """A bevásárlólista tételeit beírja a Home Assistant teendő-listájába (todo.* entitás,
    az add-on beállításában: todo_entity). A sikeresen elküldött tételek a listáról eltűnnek,
    amíg a készletük nem változik."""
    entity = _ha_todo_entity()
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not entity:
        raise HTTPException(400, "Nincs beállítva teendő-lista (add-on beállítás: todo_entity).")
    if not token:
        raise HTTPException(503, "A Home Assistant elérése nem elérhető ebben a környezetben.")
    conn = db.connect()
    sent_ids: list[int] = []
    error = None
    try:
        for s in db.shopping_list(conn):
            req = urllib.request.Request(
                "http://supervisor/core/api/services/todo/add_item",
                data=json.dumps({
                    "entity_id": entity,
                    "item": f"{s['name']} ({s['need']} {s['unit']})"[:250],
                }).encode(),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=15):
                    sent_ids.append(s["id"])
            except urllib.error.URLError as e:
                error = e
                break
        db.mark_todo_sent(conn, sent_ids)
    finally:
        conn.close()
    if error is not None:
        raise HTTPException(502, f"Nem sikerült a teendő-listába írni ({len(sent_ids)} elem elment): {error}")
    return {"sent": len(sent_ids)}


@app.get("/api/backup")
def backup():
    """Teljes mentés ZIP-ben: az adatbázis (raktar.db) és a blokkok eredeti képei (receipt_images/)."""
    conn = db.connect()
    tmp_db = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
    tmp_db.close()
    tmp_zip = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    tmp_zip.close()
    try:
        dst = sqlite3.connect(tmp_db.name)
        try:
            conn.backup(dst)
        finally:
            dst.close()
    finally:
        conn.close()
    try:
        with zipfile.ZipFile(tmp_zip.name, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(tmp_db.name, arcname="raktar.db")
            if IMG_DIR.exists():
                for img in sorted(IMG_DIR.iterdir()):
                    if IMG_NAME_RE.match(img.name):
                        zf.write(img, arcname=f"receipt_images/{img.name}")
    finally:
        os.unlink(tmp_db.name)
    name = f"raktar-mentes-{datetime.now():%Y%m%d-%H%M}.zip"
    return FileResponse(
        tmp_zip.name, filename=name, media_type="application/zip",
        background=BackgroundTask(os.unlink, tmp_zip.name),
    )


@app.post("/api/restore")
async def restore(file: UploadFile = File(...)):
    """Mentésből visszaállítás (ZIP, vagy a régi .db). Előbb ellenőrzi a fájlt, a jelenlegi
    adatbázist külön fájlba menti, így a visszaállítás sem törli véglegesen az aktuális adatokat.
    A képek hozzáadódnak a meglévőkhöz, nem írják felül más blokk képét."""
    data = await file.read()
    if not data:
        raise HTTPException(400, "Üres fájl.")
    if len(data) > MAX_RESTORE_BYTES:
        raise HTTPException(413, "A mentés túl nagy.")

    images: dict[str, bytes] = {}
    if data[:4] == b"PK\x03\x04":
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise HTTPException(400, "Ez nem egy érvényes Raktár-mentés.")
        if "raktar.db" not in zf.namelist():
            raise HTTPException(400, "A mentésben nincs adatbázis (raktar.db).")
        db_bytes = zf.read("raktar.db")
        for entry in zf.namelist():
            if entry.startswith("receipt_images/"):
                name = entry.split("/", 1)[1]
                if IMG_NAME_RE.match(name):  # csak biztonságos, ismert nevű képek
                    images[name] = zf.read(entry)
    else:
        db_bytes = data

    db_path = db.DB_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)
    staged = db_path.parent / "restore-staging.db"
    staged.write_bytes(db_bytes)
    try:
        check = sqlite3.connect(staged)
        try:
            names = {r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            check.close()
        needed = {"receipts", "products", "purchases", "locations"}
        if not needed <= names or integrity != "ok":
            raise HTTPException(400, "Ez nem egy érvényes Raktár-mentés.")
        if db_path.exists():
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            shutil.copy2(db_path, db_path.parent / f"raktar-elotte-{stamp}.db")
        os.replace(staged, db_path)
    except sqlite3.DatabaseError:
        raise HTTPException(400, "Ez nem egy érvényes Raktár-mentés.")
    finally:
        if staged.exists():
            staged.unlink()

    IMG_DIR.mkdir(parents=True, exist_ok=True)
    for name, content in images.items():
        (IMG_DIR / name).write_bytes(content)
    return {"ok": True, "images": len(images)}


@app.get("/api/receipts")
def receipts():
    conn = db.connect()
    try:
        return db.list_receipts(conn)
    finally:
        conn.close()


@app.get("/api/receipts/{receipt_id}")
def receipt_detail(receipt_id: int):
    """A blokk tételei: név, mennyiség, egységár, összeg. Ebből szerkeszthető a raktár."""
    conn = db.connect()
    try:
        data = db.get_receipt(conn, receipt_id)
        if data is None:
            raise HTTPException(404, "Nincs ilyen blokk.")
        return data
    finally:
        conn.close()


@app.get("/api/receipts/{receipt_id}/image")
def receipt_image(receipt_id: int):
    """A blokk eredeti fotója, ha van."""
    conn = db.connect()
    try:
        name = db.get_receipt_image(conn, receipt_id)
    finally:
        conn.close()
    if not name:
        raise HTTPException(404, "Ehhez a blokkhoz nincs eredeti kép.")
    path = _image_path(name)
    if not path.exists():
        raise HTTPException(404, "Az eredeti kép hiányzik a tárolóból.")
    return FileResponse(path)


@app.delete("/api/receipts/{receipt_id}")
def remove_receipt(receipt_id: int):
    conn = db.connect()
    try:
        name = db.get_receipt_image(conn, receipt_id)
        if not db.delete_receipt(conn, receipt_id):
            raise HTTPException(404, "Nincs ilyen blokk.")
    finally:
        conn.close()
    if name and IMG_NAME_RE.match(name):
        (IMG_DIR / name).unlink(missing_ok=True)
    return {"ok": True}


class ProductIn(BaseModel):
    name: str | None = None
    unit: str | None = None
    stock: float | None = None
    note: str | None = None  # a blokk rövid nevének magyarázata, üres szöveg törli
    min_stock: float | None = None  # 0 = nincs minimum, nem kerül a bevásárlólistára
    expires_on: str | None = None  # ISO dátum; üres szöveg törli, ha nincs megadva, nem változik
    expires_src: str | None = None  # 'photo' ha fotóról olvasták le, egyébként kézi
    icon: str | None = None  # kézi emodzsi; üres szöveg visszaállítja az automatikus felismerést


class LocationPatchIn(BaseModel):
    shelf_days: int | None = None  # eltarthatóság napokban; 0 vagy null = nincs beállítva


class MergeIn(BaseModel):
    into: int  # a cél-termék azonosítója, ebbe kerül a jelenlegi termék


class PurchaseIn(BaseModel):
    qty: float | None = None
    unit_price: float | None = None


@app.patch("/api/products/{product_id}")
def edit_product(product_id: int, body: ProductIn):
    if body.name is not None and not body.name.strip():
        raise HTTPException(400, "A terméknév nem lehet üres.")
    if body.unit is not None and body.unit not in ("db", "kg"):
        raise HTTPException(400, "Az egység csak db vagy kg lehet.")
    if body.stock is not None and body.stock < 0:
        raise HTTPException(400, "A készlet nem lehet negatív.")
    if body.min_stock is not None and body.min_stock < 0:
        raise HTTPException(400, "A minimum készlet nem lehet negatív.")
    expires = db._UNSET
    if body.expires_on is not None:
        if body.expires_on == "":
            expires = None
        else:
            try:
                expires = date.fromisoformat(body.expires_on).isoformat()
            except ValueError:
                raise HTTPException(400, "A lejárati dátum formátuma: ÉÉÉÉ-HH-NN.")
    icon_val = db._UNSET
    if body.icon is not None:
        icon_val = body.icon.strip()[:16] or None
    conn = db.connect()
    try:
        if not db.get_product(conn, product_id):
            raise HTTPException(404, "Nincs ilyen termék.")
        db.update_product(
            conn, product_id,
            name=body.name.strip() if body.name is not None else None,
            unit=body.unit, stock=body.stock,
            note=body.note.strip() if body.note is not None else None,
            min_stock=body.min_stock,
            expires_on=expires,
            icon=icon_val,
            expires_src="photo" if body.expires_src == "photo" else "manual",
        )
        return {"ok": True}
    finally:
        conn.close()


@app.patch("/api/locations/{location_id}")
def edit_location(location_id: int, body: LocationPatchIn):
    if body.shelf_days is not None and not (0 <= body.shelf_days <= 3650):
        raise HTTPException(400, "Az eltarthatóság 0 és 3650 nap között lehet.")
    conn = db.connect()
    try:
        if not db.set_location_shelf(conn, location_id, body.shelf_days or None):
            raise HTTPException(404, "Nincs ilyen hely.")
        return {"ok": True}
    finally:
        conn.close()


@app.get("/api/stats")
def stats():
    conn = db.connect()
    try:
        return db.stats(conn)
    finally:
        conn.close()


@app.post("/api/products/{product_id}/merge")
def merge_product(product_id: int, body: MergeIn):
    conn = db.connect()
    try:
        db.merge_products(conn, product_id, body.into)
        return {"ok": True}
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    finally:
        conn.close()


@app.get("/api/products/{product_id}/purchases")
def product_purchases(product_id: int):
    conn = db.connect()
    try:
        return db.list_purchases(conn, product_id)
    finally:
        conn.close()


@app.patch("/api/purchases/{purchase_id}")
def edit_purchase(purchase_id: int, body: PurchaseIn):
    if body.qty is not None and body.qty <= 0:
        raise HTTPException(400, "A mennyiségnek pozitívnak kell lennie.")
    if body.unit_price is not None and body.unit_price < 0:
        raise HTTPException(400, "Az egységár nem lehet negatív.")
    conn = db.connect()
    try:
        if not db.update_purchase(conn, purchase_id, qty=body.qty, unit_price=body.unit_price):
            raise HTTPException(404, "Nincs ilyen tétel.")
        return {"ok": True}
    finally:
        conn.close()


class LocationIn(BaseModel):
    name: str


class ProductLocationIn(BaseModel):
    location_id: int | None = None  # null = nincs hely megadva


@app.get("/api/locations")
def locations():
    conn = db.connect()
    try:
        return db.list_locations(conn)
    finally:
        conn.close()


@app.post("/api/locations")
def create_location(body: LocationIn):
    name = body.name.strip()
    if not name or len(name) > 40:
        raise HTTPException(400, "A hely neve 1-40 karakter legyen.")
    conn = db.connect()
    try:
        try:
            return {"id": db.add_location(conn, name)}
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Ilyen nevű hely már van.")
    finally:
        conn.close()


@app.delete("/api/locations/{location_id}")
def remove_location(location_id: int):
    conn = db.connect()
    try:
        if not db.delete_location(conn, location_id):
            raise HTTPException(404, "Nincs ilyen hely.")
        return {"ok": True}
    finally:
        conn.close()


@app.put("/api/products/{product_id}/location")
def set_location(product_id: int, body: ProductLocationIn):
    conn = db.connect()
    try:
        if not db.get_product(conn, product_id):
            raise HTTPException(404, "Nincs ilyen termék.")
        if body.location_id is not None and conn.execute(
            "SELECT 1 FROM locations WHERE id = ?", (body.location_id,)
        ).fetchone() is None:
            raise HTTPException(404, "Nincs ilyen hely.")
        db.set_product_location(conn, product_id, body.location_id)
        return {"ok": True}
    finally:
        conn.close()


@app.get("/")
def index():
    # a Companion app WebView-ja ne tartsa meg a régi felületet frissítés után
    return FileResponse(
        STATIC / "index.html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )


class ManualIn(BaseModel):
    name: str
    unit: str = "db"  # db vagy kg
    qty: float = 1
    location_id: int | None = None
    ean: str | None = None
    note: str | None = None
    expires_on: str | None = None  # ISO dátum, a felismert vagy kézzel javított lejárat
    expires_src: str | None = None  # 'photo' ha a dátumot fotóról olvasták le és nem javították, egyébként kézi


@app.post("/api/date/scan")
async def date_scan(file: UploadFile = File(...)):
    """Csak a lejárati dátum leolvasása a fotóról (vonalkódot nem keres, adatbázisba nem ír).
    A felhasználó a termék-űrlapon ellenőrzi, és mentéskor kerül be."""
    data = await file.read()
    if not data:
        raise HTTPException(400, "Üres fájl.")
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(413, "A kép túl nagy.")
    try:
        exp = scan.ocr_expiry(data)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise HTTPException(500, "A kép szövegének felismerése nem sikerült.")
    return {"expires_on": exp}


@app.post("/api/photo/scan")
async def photo_scan(file: UploadFile = File(...)):
    """Fotóból javaslat: vonalkód → ismert termék, vagy Open Food Facts név, vagy a csomagolás OCR-ja.
    Nem ír az adatbázisba, csak javaslatot ad, a felvételt a felhasználó erősíti meg."""
    data = await file.read()
    if not data:
        raise HTTPException(400, "Üres fájl.")
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(413, "A kép túl nagy.")
    try:
        ean = scan.decode_ean(data)
    except scan.ScanUnavailable as e:
        raise HTTPException(503, str(e))
    except Exception:
        ean = None  # a kép nem olvasható vonalkódként, megyünk tovább OCR-rel
    conn = db.connect()
    try:
        if ean:
            known = db.find_by_ean(conn, ean)
            if known is not None:
                row = db.get_product(conn, known)
                return {"source": "known", "ean": ean, "product_id": known,
                        "name": row["name"], "unit": row["unit"], "quantity": "", "expires_on": None}
        suggestion = None
        if ean:
            off = scan.lookup_off(ean)
            if off:
                suggestion = {"source": "barcode", "ean": ean, "name": off["name"], "quantity": off["quantity"],
                              "expires_on": None}
        if suggestion is None:
            try:
                ocr = scan.ocr_package(data)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                raise HTTPException(500, "A kép szövegének felismerése nem sikerült.")
            suggestion = {"source": "ocr", "ean": ean, "name": ocr["name"], "quantity": ocr["quantity"],
                          "expires_on": ocr.get("expires_on")}
        suggestion["product_id"] = db.match_product(conn, re.sub(r"\s+", " ", suggestion["name"]).upper()) \
            if suggestion["name"] else None
        suggestion["unit"] = (db.get_product(conn, suggestion["product_id"])["unit"]
                              if suggestion["product_id"] else "db")
        return suggestion
    finally:
        conn.close()


@app.post("/api/stock/manual")
def stock_manual(body: ManualIn):
    name = re.sub(r"\s+", " ", body.name).strip()
    if not name:
        raise HTTPException(400, "A terméknév kötelező.")
    if body.unit not in ("db", "kg"):
        raise HTTPException(400, "Az egység db vagy kg lehet.")
    if body.qty <= 0:
        raise HTTPException(400, "A mennyiségnek pozitívnak kell lennie.")
    expires_on = (body.expires_on or "").strip() or None
    if expires_on:
        try:
            date.fromisoformat(expires_on)
        except ValueError:
            raise HTTPException(400, "A lejárati dátum formátuma: ÉÉÉÉ-HH-NN.")
    conn = db.connect()
    try:
        pid = db.add_stock_manual(conn, name, body.unit, body.qty, body.location_id,
                                  body.ean, (body.note or "").strip() or None, expires_on=expires_on,
                                  expires_src="photo" if body.expires_src == "photo" else "manual")
        return {"ok": True, "product_id": pid}
    except ValueError as e:
        raise HTTPException(400, str(e))
    finally:
        conn.close()


@app.middleware("http")
async def publish_after_change(request, call_next):
    """Sikeres módosítás után frissíti a HA érzékelőket (a háttérben, nem lassítja a választ)."""
    response = await call_next(request)
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.url.path.startswith("/api/") \
            and response.status_code < 400:
        ha.publish_async()
    return response


app.mount("/static", StaticFiles(directory=STATIC), name="static")

# induláskor is közzéteszünk, hogy az érzékelők azonnal éljenek
ha.publish_async()
