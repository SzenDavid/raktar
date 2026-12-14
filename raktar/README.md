# Raktár – bevásárló-készlet és árfigyelés (1. verzió)

Lidl blokk szövegének beillesztésével készletet vezet, és figyeli a termékek áremelkedését.
Home Assistantban az oldalsávban jelenik meg (Ingress), a HA mobilappjából is elérhető.

## Mit tud most
- Blokk beillesztése (a teljes szöveg), a tételek és kedvezmények automatikus feldolgozása
- Készletlista termékenként (darab vagy kg), utolsó ár, előző ár, árváltozás (%)
- Árváltozás-figyelmeztetés (alapból 5%-tól), ár-előzmény minisparkline-nal és részletes listával
- „−1” gomb a fogyasztáshoz
- Blokkok listája, törlés (a törlés visszaveszi a készletet)
- Duplikált blokk észlelése (ugyanaz a dátum és összeg)

## Telepítés (helyi add-onként)

1. Másold a `raktar` mappát a Home Assistant `/addons` könyvtárába. Ehhez a Samba add-on
   (`\\<HA-IP>\addons`) vagy az SSH add-on használható.
   Eredmény: `/addons/raktar/config.yaml`, `/addons/raktar/Dockerfile`, `/addons/raktar/app/...`
2. HA-ban: **Beállítások → Add-onok → Add-on bolt → ⋮ → Ellenőrzés frissítésekre**
   (a helyi add-onok a bolt tetején jelennek meg, „Helyi add-onok” alatt).
3. Telepítsd a **Raktár** add-ont, indítsd el, és kapcsold be a „Megjelenítés az oldalsávon” opciót.

Az adatok a `/data/raktar.db` fájlban maradnak meg az add-on frissítésein és újraindításain is.

## Használat
- **+ Blokk** gomb → illeszd be a blokk szövegét → Feldolgozás.
- Egy tétel kártyáján az ár és a készlet látszik. A piros/zöld nyíl az utolsó vásárláshoz képest mutatja az árváltozást.
- A sárga keret az ≥5%-os árváltozást jelzi.

## Ismert korlátok (1. verzió)
- Csak bemásolós bevitel. Az automatikus Lidl-import később külön lépés.
- A készlet csak vásárlással nő, a fogyasztást kézzel kell jelezni (−1 gomb).
- Az árváltozás-figyelmeztetés csak a felületen látszik, HA-értesítés még nincs.
- A Dockerfile és a helyi add-on telepítése nincs HA-n tesztelve, hibánál a hibaüzenetet kérjük.
