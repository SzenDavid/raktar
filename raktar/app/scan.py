"""Fotó alapú termékfelvétel: vonalkód-olvasás, névkeresés vonalkód alapján (Open Food Facts),
és ha az nem sikerül, a csomagolás szövegének OCR-olvasása."""
import io
import json
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    import zxingcpp
    from PIL import Image
except ImportError:  # helyi futtatásnál nincs telepítve, a végpont ilyenkor jelez
    zxingcpp = None
    Image = None

OFF_URL = "https://world.openfoodfacts.org/api/v2/product/{ean}.json?fields=product_name,quantity,brands"
USER_AGENT = "Raktar-HA-addon/0.4 (https://github.com/SzenDavid/raktar)"
QTY_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kg|g|ml|cl|dl|l)\b", re.IGNORECASE)


class ScanUnavailable(RuntimeError):
    pass


def decode_ean(data: bytes) -> str | None:
    """Az első EAN/UPC jellegű vonalkódot adja vissza, ha van a képen."""
    if zxingcpp is None or Image is None:
        raise ScanUnavailable("A vonalkód-olvasó nincs telepítve az add-onban.")
    img = Image.open(io.BytesIO(data)).convert("RGB")
    for code in zxingcpp.read_barcodes(img):
        text = (code.text or "").strip()
        if text.isdigit() and len(text) in (8, 12, 13, 14):
            return text
    return None


def lookup_off(ean: str) -> dict | None:
    """Termék neve és csomagolási mérete az Open Food Facts adatbázisából. Ha nincs ilyen, None."""
    req = urllib.request.Request(OFF_URL.format(ean=ean), headers={"User-Agent": USER_AGENT})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (429, 503) and attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            return None
        except (urllib.error.URLError, TimeoutError, ValueError):
            return None
    if data.get("status") != 1:
        return None
    product = data.get("product") or {}
    name = (product.get("product_name") or "").strip()
    if not name:
        return None
    brand = (product.get("brands") or "").split(",")[0].strip()
    full = f"{brand} {name}" if brand and brand.lower() not in name.lower() else name
    return {"name": full, "quantity": (product.get("quantity") or "").strip()}


def ocr_package(data: bytes) -> dict:
    """A csomagolás szövegéből becsüli a nevet (az első értelmes sor) és a nettó mennyiséget."""
    with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as tmp:
        tmp.write(data)
        path = tmp.name
    try:
        out = subprocess.run(
            ["tesseract", path, "stdout", "-l", "hun", "--psm", "11"],
            capture_output=True, text=True, timeout=60, check=True,
        ).stdout
    finally:
        Path(path).unlink(missing_ok=True)
    return parse_package_text(out)


def parse_package_text(text: str) -> dict:
    name = ""
    for line in text.splitlines():
        clean = re.sub(r"\s+", " ", line).strip(" -_*|:.,")
        letters = sum(ch.isalpha() for ch in clean)
        if letters >= 4 and letters >= len(clean) * 0.5 and not QTY_RE.fullmatch(clean):
            name = clean
            break
    qty = ""
    match = QTY_RE.search(text)
    if match:
        qty = f"{match.group(1)} {match.group(2).lower()}"
    return {"name": name, "quantity": qty}
