"""Termékképek keresése Open Food Facts adatbázisban (név alapján).

A kép URL-jét tároljuk, a képet nem töltjük le. Ha nincs találat, a felület
emoji-helyettesítőt mutat, és a kép kézzel is megadható.
"""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

OFF_SEARCH = "https://world.openfoodfacts.org/cgi/search.pl"
UA = "RaktarHA/0.1 (home-assistant add-on)"
# Az OFF keresés kb. 10 kérés/perc korlátot kér, ezért kérések között várunk.
MIN_INTERVAL = 6.0
_last_call = 0.0


class TempError(Exception):
    """Átmeneti hiba (503/429): a szolgáltatás most nem elérhető."""


def clean_name(name: str) -> str:
    s = re.sub(r"\([^)]*\)?", " ", name)          # zárójeles részek (pl. "(6)", "(26")
    s = re.sub(r"\d+[.,]?\d*\s*(kg|db|g|l|ml|%)", " ", s, flags=re.I)
    s = re.sub(r"\b(KG|DB)\b", " ", s, flags=re.I)
    s = re.sub(r"[,.:;%/\-]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _throttle():
    global _last_call
    wait = MIN_INTERVAL - (time.monotonic() - _last_call)
    if wait > 0:
        time.sleep(wait)
    _last_call = time.monotonic()


def _search(query: str, timeout: float) -> dict:
    params = urllib.parse.urlencode({
        "search_terms": query, "search_simple": 1, "action": "process", "json": 1,
        "page_size": 5, "fields": "product_name,image_front_small_url",
    })
    req = urllib.request.Request(f"{OFF_SEARCH}?{params}", headers={"User-Agent": UA})
    for attempt in range(3):
        _throttle()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503):
                raise
            if attempt < 2:
                time.sleep(10 * (attempt + 1))  # újrapróbálkozás növekvő várakozással
                continue
            raise TempError("Az Open Food Facts most túlterhelt, próbáld meg később.") from e
    raise TempError("Az Open Food Facts most nem elérhető.")


def lookup(name: str, timeout: float = 10.0):
    """Visszaad egy (kép_url, találat_neve) párt, vagy None-t."""
    query = clean_name(name)
    if len(query) < 3:
        return None
    data = _search(query, timeout)
    for p in data.get("products", []):
        url = p.get("image_front_small_url")
        if url:
            return url, p.get("product_name") or query
    return None
