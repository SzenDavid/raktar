"""Fotó alapú termékfelvétel: vonalkód-olvasás, névkeresés vonalkód alapján (Open Food Facts),
és ha az nem sikerül, a csomagolás szövegének OCR-olvasása."""
import datetime as _dt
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


def _ocr_text(data: bytes) -> str:
    with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as tmp:
        tmp.write(data)
        path = tmp.name
    try:
        return subprocess.run(
            ["tesseract", path, "stdout", "-l", "hun", "--psm", "11"],
            capture_output=True, text=True, timeout=60, check=True,
        ).stdout
    finally:
        Path(path).unlink(missing_ok=True)


def ocr_package(data: bytes) -> dict:
    """A csomagolás szövegéből becsüli a nevet (az első értelmes sor) és a nettó mennyiséget."""
    return parse_package_text(_ocr_text(data))


def ocr_expiry(data: bytes) -> str | None:
    """Csak a lejárati dátumot keresi a képen (vonalkódot és nevet nem), ISO formában vagy None."""
    return parse_expiry(_ocr_text(data))


# Dátumformátumok: 2026.12.30 / 2026. 12. 30. / 2026-12-30 / 30.12.2026 / 30/12/2026
DATE_PATTERNS = [
    re.compile(r"(?P<y>20\d{2})\s*[.\-/]\s*(?P<m>\d{1,2})\s*[.\-/]\s*(?P<d>\d{1,2})"),
    re.compile(r"(?P<d>\d{1,2})\s*[.\-/]\s*(?P<m>\d{1,2})\s*[.\-/]\s*(?P<y>20\d{2})"),
]
# kulcsszavak, amelyek után a lejárati dátum szokott állni
EXPIRY_KEYWORDS = re.compile(
    r"(lejár|fogyaszth|minőség|megőrzési|szavatoss|felhasznál|best\s*before|use\s*by|exp\b|bbd)",
    re.IGNORECASE,
)


def _to_iso(match) -> str | None:
    try:
        return _dt.date(int(match.group("y")), int(match.group("m")), int(match.group("d"))).isoformat()
    except ValueError:
        return None


def find_dates(text: str) -> list[tuple[str, bool]]:
    """Dátumok a szövegben: (ISO dátum, áll-e lejárati kulcsszó ugyanabban vagy a következő sorban)."""
    lines = text.splitlines()
    found: list[tuple[str, bool]] = []
    for i, line in enumerate(lines):
        near = line + " " + (lines[i + 1] if i + 1 < len(lines) else "")
        keyed = bool(EXPIRY_KEYWORDS.search(near))
        for pat in DATE_PATTERNS:
            for m in pat.finditer(line):
                iso = _to_iso(m)
                if iso:
                    found.append((iso, keyed))
    return found


def parse_expiry(text: str) -> str | None:
    """A csomagolás lejárati dátuma, ha egyértelműen felismerhető. Kulcsszóval jelölt dátumot
    részesít előnyben; kulcsszó nélkül csak akkor ad vissza dátumot, ha egyetlen jövőbeli dátum van."""
    today = _dt.date.today()
    dates = find_dates(text)
    keyed = sorted({d for d, k in dates if k})
    if keyed:
        return keyed[0]
    future = sorted({d for d, _ in dates if _dt.date.fromisoformat(d) >= today - _dt.timedelta(days=1)})
    if len(future) == 1:
        return future[0]
    return None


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
    return {"name": name, "quantity": qty, "expires_on": parse_expiry(text)}
