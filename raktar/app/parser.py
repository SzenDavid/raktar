"""Lidl blokk szöveg feldolgozása.

A bemásolt blokk soraiból kiszedi a tételeket, a mennyiségeket, a kedvezményeket
és a dátumot. Súlyos/darabos tételeknél a mennyiség a névsor előtti sorból jön.
"""
import re
from datetime import date

ITEM_RE = re.compile(r"^(?P<name>.+?)\s+(?P<total>-?\d+(?: \d{3})*)\s+e?[A-Z]\d{2}\s*$")
QTY_RE = re.compile(
    r"^(?P<qty>\d+(?:[.,]\d+)?)\s*(?P<unit>kg|db)[^\d]{0,12}?(?P<price>\d[\d ]*(?:[.,]\d+)?)\s*Ft"
)
# OCR gyakran szétszedi a sort: "3,000 db *" és külön sorban "329,00 Ft /db".
# A szorzójel az OCR-ben más jelnek is látszhat (*, x, idézőjel), ezért bármilyen rövid nem-számjegy jel elfogadott.
QTY_ONLY_RE = re.compile(r"^(?P<qty>\d+(?:[.,]\d+)?)\s*(?P<unit>kg|db)[^\d]{0,12}$")
PRICE_ONLY_RE = re.compile(r"^(?P<price>\d[\d ]*(?:[.,]\d+)?)\s*Ft\b")
SUM_RE = re.compile(r"^ÖSSZESEN:?\s*(?P<total>\d+(?: \d{3})*)\s*Ft")
DATE_RE = re.compile(r"(\d{4})\.(\d{2})\.(\d{2})")


def _num(s: str) -> int:
    return int(s.replace(" ", ""))


def normalize_key(name: str) -> str:
    return re.sub(r"\s+", " ", name.strip()).upper()


def parse_receipt(text: str) -> dict:
    items: list[dict] = []
    basket_discounts: list[int] = []
    pending: tuple[float, str, float] | None = None
    subtotal_seen = False
    grand_total: int | None = None
    warnings: list[str] = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("RÉSZÖSSZEG"):
            subtotal_seen = True
            continue
        m = SUM_RE.match(line)
        if m:
            grand_total = _num(m.group("total"))
            break
        m = QTY_RE.match(line)
        if m:
            price = float(m.group("price").replace(" ", "").replace(",", "."))
            pending = (float(m.group("qty").replace(",", ".")), m.group("unit"), price)
            continue
        m = QTY_ONLY_RE.match(line)
        if m:
            pending = (float(m.group("qty").replace(",", ".")), m.group("unit"), None)
            continue
        if pending and pending[2] is None:
            m = PRICE_ONLY_RE.match(line)
            if m:
                price = float(m.group("price").replace(" ", "").replace(",", "."))
                pending = (pending[0], pending[1], price)
                continue
        m = ITEM_RE.match(line)
        if not m:
            continue

        name = m.group("name").strip()
        total = _num(m.group("total"))

        # kedvezmény: a fizetés előtt az előző tételhez tartozik, utána kosárszintű
        if "KEDVEZMÉNY" in name.upper() and total < 0:
            if subtotal_seen or not items:
                basket_discounts.append(total)
            else:
                items[-1]["discount"] += total
            continue

        qty, unit, price = pending if pending else (1.0, "db", None)
        pending = None
        items.append({
            "name": name,
            "key": normalize_key(name),
            "qty": qty,
            "unit": unit,
            "price": price,  # a blokkon kiírt egységár (pl. Ft/kg), kedvezmény előtt
            "total": total,
            "discount": 0,
            "deposit": "Visszav" in name,
        })

    receipt_date = None
    dm = DATE_RE.search(text)
    if dm:
        receipt_date = date(int(dm.group(1)), int(dm.group(2)), int(dm.group(3))).isoformat()

    # ellenőrzés: a tételek + kedvezmények összege egyezzen a blokk végösszegével
    computed = sum(i["total"] + i["discount"] for i in items) + sum(basket_discounts)
    if grand_total is None:
        warnings.append("Nem találtam ÖSSZESEN sort, az összeg-ellenőrzés kimaradt.")
    elif computed != grand_total:
        warnings.append(f"Az összeg nem stimmel: a tételekből {computed} Ft, a blokkon {grand_total} Ft.")

    for it in items:
        it["net"] = it["total"] + it["discount"]
        # a kiírt egységár a mérvadó (kg-os tételnél ez látszik igazán az árváltozásban);
        # ha nincs kiírva, a nettó összegből számoljuk
        if it["price"] is not None:
            it["unit_price"] = it["price"]
        else:
            it["unit_price"] = round(it["net"] / it["qty"], 2) if it["qty"] else it["net"]

    return {
        "date": receipt_date,
        "total": grand_total,
        "items": items,
        "basket_discounts": sum(basket_discounts),
        "warnings": warnings,
    }
