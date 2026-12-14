import subprocess
import tempfile
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import db
import images
from parser import parse_receipt

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="Raktár")


class ReceiptIn(BaseModel):
    text: str
    force: bool = False


class ConsumeIn(BaseModel):
    amount: float = 1.0


MAX_IMAGE_BYTES = 10 * 1024 * 1024


@app.post("/api/ocr")
async def ocr(file: UploadFile = File(...)):
    """Képből szöveget olvas ki (Tesseract, magyar nyelv). A szöveget a felület
    megmutatja ellenőrzésre, a mentés külön lépés."""
    data = await file.read()
    if not data:
        raise HTTPException(400, "Üres fájl.")
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(413, "A kép túl nagy (max. 10 MB).")
    suffix = Path(file.filename or "kep.png").suffix or ".png"
    with tempfile.NamedTemporaryFile(suffix=suffix) as tmp:
        tmp.write(data)
        tmp.flush()
        try:
            out = subprocess.run(
                ["tesseract", tmp.name, "stdout", "-l", "hun", "--psm", "6"],
                capture_output=True, text=True, timeout=90, check=True,
            )
        except subprocess.CalledProcessError as e:
            raise HTTPException(500, "OCR hiba: " + (e.stderr or "ismeretlen")[:300])
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "Az OCR túl sokáig tartott.")
    return {"text": out.stdout}


@app.post("/api/receipts")
def create_receipt(body: ReceiptIn):
    parsed = parse_receipt(body.text)
    if not parsed["items"]:
        raise HTTPException(400, "Nem találtam tételeket a szövegben.")
    conn = db.connect()
    try:
        dup = db.find_duplicate_receipt(conn, parsed["date"], parsed["total"])
        if dup and not body.force:
            return JSONResponse(
                status_code=409,
                content={"detail": "Ez a blokk már szerepel (ugyanaz a dátum és összeg).", "receipt_id": dup["id"]},
            )
        receipt_id = db.add_receipt(conn, parsed)
    finally:
        conn.close()
    return {
        "receipt_id": receipt_id,
        "date": parsed["date"],
        "total": parsed["total"],
        "items_added": sum(1 for i in parsed["items"] if not i["deposit"]),
        "skipped": [i["name"] for i in parsed["items"] if i["deposit"]],
        "warnings": parsed["warnings"],
    }


@app.get("/api/products")
def products():
    conn = db.connect()
    try:
        return db.list_products(conn)
    finally:
        conn.close()


@app.post("/api/products/{product_id}/consume")
def consume(product_id: int, body: ConsumeIn):
    conn = db.connect()
    try:
        return {"stock": db.consume(conn, product_id, body.amount)}
    finally:
        conn.close()


@app.get("/api/receipts")
def receipts():
    conn = db.connect()
    try:
        return db.list_receipts(conn)
    finally:
        conn.close()


@app.delete("/api/receipts/{receipt_id}")
def remove_receipt(receipt_id: int):
    conn = db.connect()
    try:
        if not db.delete_receipt(conn, receipt_id):
            raise HTTPException(404, "Nincs ilyen blokk.")
        return {"ok": True}
    finally:
        conn.close()


class ImageIn(BaseModel):
    url: str | None = None  # ha megadjuk, kézi URL-t mentünk, különben keresünk


def _find_image(name: str):
    try:
        return images.lookup(name)
    except images.TempError as e:  # OFF túlterhelt / korlátozva
        raise HTTPException(503, str(e))
    except Exception as e:  # hálózati hiba, rossz válasz stb.
        raise HTTPException(502, f"Képkeresés nem sikerült: {e}")


@app.post("/api/products/{product_id}/image")
def set_product_image(product_id: int, body: ImageIn):
    conn = db.connect()
    try:
        product = db.get_product(conn, product_id)
        if not product:
            raise HTTPException(404, "Nincs ilyen termék.")
        if body.url:
            db.set_image(conn, product_id, body.url, "kézi")
            return {"image_url": body.url, "image_match": "kézi"}
        found = _find_image(product["name"])
        if not found:
            return JSONResponse(status_code=404, content={"detail": "Nem találtam képet ehhez a termékhez."})
        url, match = found
        db.set_image(conn, product_id, url, match)
        return {"image_url": url, "image_match": match}
    finally:
        conn.close()


@app.post("/api/images/lookup-missing")
def lookup_missing(limit: int = 15):
    """Azoknak a termékeknek keres képet, amelyeknek még nincs."""
    conn = db.connect()
    try:
        todo = db.products_without_image(conn, limit)
        found = 0
        checked = 0
        stopped = False
        for p in todo:
            try:
                res = images.lookup(p["name"])
            except images.TempError:
                stopped = True  # OFF most nem válaszol: nem írunk jelölést, a többit majd legközelebb
                break
            except Exception:
                continue  # átmeneti hiba: a termék marad „kép nélkül”, legközelebb újra próbáljuk
            checked += 1
            if res:
                db.set_image(conn, p["id"], res[0], res[1])
                found += 1
            else:
                # üres értéket írunk, hogy ne próbálkozzunk újra minden alkalommal
                db.set_image(conn, p["id"], "", None)
        return {"checked": checked, "found": found, "stopped": stopped}
    finally:
        conn.close()


class ProductIn(BaseModel):
    name: str | None = None
    unit: str | None = None
    stock: float | None = None
    note: str | None = None  # a blokk rövid nevének magyarázata, üres szöveg törli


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
    conn = db.connect()
    try:
        if not db.get_product(conn, product_id):
            raise HTTPException(404, "Nincs ilyen termék.")
        db.update_product(
            conn, product_id,
            name=body.name.strip() if body.name is not None else None,
            unit=body.unit, stock=body.stock,
            note=body.note.strip() if body.note is not None else None,
        )
        return {"ok": True}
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


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
