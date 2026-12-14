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


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
