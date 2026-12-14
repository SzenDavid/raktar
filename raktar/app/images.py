"""Termékképek keresése Open Food Facts adatbázisban (név alapján).

A kép URL-jét tároljuk, a képet nem töltjük le. Ha nincs találat, a felület
emoji-helyettesítőt mutat, és a kép kézzel is megadható.
"""
import json
import re
import urllib.parse
import urllib.request

OFF_SEARCH = "https://world.openfoodfacts.org/cgi/search.pl"
UA = "RaktarHA/0.1 (home-assistant add-on)"


def clean_name(name: str) -> str:
    s = re.sub(r"\([^)]*\)?", " ", name)          # zárójeles részek (pl. "(6)", "(26")
    s = re.sub(r"\d+[.,]?\d*\s*(kg|db|g|l|ml|%)", " ", s, flags=re.I)
    s = re.sub(r"\b(KG|DB)\b", " ", s, flags=re.I)
    s = re.sub(r"[,.:;%/\-]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def lookup(name: str, timeout: float = 10.0):
    """Visszaad egy (kép_url, találat_neve) párt, vagy None-t."""
    query = clean_name(name)
    if len(query) < 3:
        return None
    params = urllib.parse.urlencode({
        "search_terms": query, "search_simple": 1, "action": "process", "json": 1,
        "page_size": 5, "fields": "product_name,image_front_small_url",
    })
    req = urllib.request.Request(f"{OFF_SEARCH}?{params}", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    for p in data.get("products", []):
        url = p.get("image_front_small_url")
        if url:
            return url, p.get("product_name") or query
    return None
