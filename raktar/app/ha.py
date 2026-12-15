"""Home Assistant állapotok: a Raktár összesítői érzékelőként (sensor.raktar_*) jelennek meg,
hogy a HA főoldalán kártyán mutathatók legyenek. A Supervisor proxyn keresztül írunk,
ehhez a config.yaml homeassistant_api jogosultsága kell."""
import json
import os
import sys
import threading
import urllib.request

import db

SUPERVISOR_STATES = "http://supervisor/core/api/states"
MAX_ITEMS = 80  # az attribútumok mérete korlátozott, ennél többet nem küldünk


def _post_state(entity_id: str, state, attributes: dict) -> None:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return  # helyi futtatásnál nincs HA, nincs mit tenni
    req = urllib.request.Request(
        f"{SUPERVISOR_STATES}/{entity_id}",
        data=json.dumps({"state": str(state), "attributes": attributes}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10):
        pass


def publish_all() -> None:
    conn = db.connect()
    try:
        products = db.list_products(conn)
        shopping = db.shopping_list(conn)
        stats = db.stats(conn)
    finally:
        conn.close()

    stocked = [p for p in products if p["stock"] > 0]
    _post_state("sensor.raktar_keszlet", len(stocked), {
        "friendly_name": "Raktár készlet", "unit_of_measurement": "termék", "icon": "mdi:cart",
        "items": [{"name": p["name"], "stock": p["stock"], "unit": p["unit"], "location": p["location"]}
                  for p in stocked][:MAX_ITEMS],
    })
    _post_state("sensor.raktar_bevasarlolista", len(shopping), {
        "friendly_name": "Raktár bevásárlólista", "icon": "mdi:cart-plus",
        "items": [f"{s['name']} ({s['need']} {s['unit']})" for s in shopping][:MAX_ITEMS],
    })
    expiring = stats["expiring"]
    _post_state("sensor.raktar_lejar_hamarosan", len(expiring), {
        "friendly_name": "Raktár hamarosan lejár", "icon": "mdi:calendar-alert",
        "items": [{"name": e["name"], "expires_on": e["expires_on"], "days_left": e["days_left"],
                   "location": e["location"]} for e in expiring][:MAX_ITEMS],
    })
    latest = stats["monthly"][0] if stats["monthly"] else None
    _post_state("sensor.raktar_havi_koltes", latest["total"] if latest else 0, {
        "friendly_name": "Raktár havi költés", "unit_of_measurement": "Ft", "icon": "mdi:cash",
        "month": latest["month"] if latest else None,
        "months": [{"month": m["month"], "total": m["total"], "items": m["items"]} for m in stats["monthly"]],
    })


def _safe_publish() -> None:
    try:
        publish_all()
    except Exception as e:  # a HA-elérés hibája ne törje meg a Raktár működését
        print(f"HA állapot közzététele sikertelen: {e}", file=sys.stderr, flush=True)


def publish_async() -> None:
    threading.Thread(target=_safe_publish, daemon=True).start()
