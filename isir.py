"""Stahování akcí insolvenčního rejstříku (ISIR) z veřejné webové služby ISIR_PUBLIC_WS.

Služba vrací akce (události řízení) po 1 000 kusech podle pořadového čísla, hromadný soubor
neexistuje. Skript proto pokračuje od posledního staženého čísla a dodržuje provozní podmínky
ISIR: nejvýš 3 000 požadavků denně a 50 za minutu (výchozí interval 30 s = 2 880 denně).
Celá historie od roku 2008 je přes 50 tisíc volání, tedy zhruba tři až čtyři týdny běhu;
měsíční aktualizace pak potřebuje jen stovky volání.

Z akcí se skládá jeden řádek na řízení (spisovou značku) jen s tím, co je potřeba pro souhrnné
počty: datum první akce, dlužník (druh osoby, IČ, právní forma, obec, PSČ, okres), historie stavů
řízení s daty a datum zrušení či skončení věci. Jména, rodná čísla, data narození ani ulice se
neukládají. Data jsou jen v data/isir/ (není v repozitáři; v GitHub Actions v cache, která není
veřejně ke stažení), výstupy obsahují jen souhrnné počty.

Výstup:
    data/isir/rizeni.csv.gz   řízení: spis, prvni_akce, druh_osoby, ic, pravni_forma, druh_adresy,
                              obec, psc, okres, stavy („RRRR-MM-DD STAV|…“), vec_zrusena, skonceni
    data/isir/posledni_id.txt pořadové číslo poslední zpracované akce (pokračování po přerušení)
    data/isir/stav.json       průběh stahování

Použití:
    python isir.py                     # stahuje, dokud nedožene aktuální stav
    python isir.py --interval 30       # pauza mezi voláními v sekundách
    python isir.py --max-volani 500    # skončí po daném počtu volání
    python isir.py --max-minut 330     # skončí po daném čase (běh v GitHub Actions, limit 6 h)
"""
import argparse
import csv
import gzip
import html
import os
import json
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
SLOZKA = Path(os.environ.get("ISIR_SLOZKA", ROOT / "data" / "isir"))
RIZENI = SLOZKA / "rizeni.csv.gz"
AKCE = SLOZKA / "akce.csv"  # starší formát (řádek na akci), při prvním spuštění se převede
POSLEDNI = SLOZKA / "posledni_id.txt"
STAV = SLOZKA / "stav.json"
ULOZIT_PO = 50  # volání mezi průběžnými uloženími

URL = "https://isir.justice.cz:8443/isir_public_ws/IsirWsPublicService"
HLAVICKY = {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""',
            "User-Agent": "opendatabrno-subjekty (souhrnne statistiky)"}
DOTAZ_ID = ('<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
            'xmlns:typ="http://isirpublicws.cca.cz/types/"><soapenv:Body><typ:getIsirWsPublicIdDataRequest>'
            '<idPodnetu>{id}</idPodnetu></typ:getIsirWsPublicIdDataRequest></soapenv:Body></soapenv:Envelope>')
DOTAZ_POSLEDNI = ('<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
                  'xmlns:typ="http://isirpublicws.cca.cz/types/"><soapenv:Body>'
                  '<typ:getIsirWsPublicPosledniIdDataRequest/></soapenv:Body></soapenv:Envelope>')

POLE = ["id", "zalozeno", "zverejneno", "spis", "typ", "stav", "vec_zrusena", "udalost_zrusena",
        "skonceni", "role", "druh_osoby", "ic", "pravni_forma", "druh_adresy", "obec", "psc", "okres"]
POLE_RIZENI = ["spis", "prvni_akce", "druh_osoby", "ic", "pravni_forma", "druh_adresy", "obec", "psc",
               "okres", "stavy", "vec_zrusena", "skonceni"]
DLUZNIK = ["druh_osoby", "ic", "pravni_forma", "druh_adresy", "obec", "psc", "okres"]


def lokalni(tag):
    return tag.rsplit("}", 1)[-1]


def text(el, jmeno):
    for x in el.iter():
        if lokalni(x.tag) == jmeno:
            return (x.text or "").strip()
    return ""


def volani(telo, pokusu=6):
    """SOAP volání s opakováním při výpadku (prodlužující se pauza, max. ~30 min)."""
    for pokus in range(pokusu):
        try:
            r = requests.post(URL, data=telo.encode("utf-8"), headers=HLAVICKY, timeout=180)
            if r.status_code == 200:
                return ET.fromstring(r.content)
            chyba = f"HTTP {r.status_code}"
        except (requests.RequestException, ET.ParseError) as e:
            chyba = str(e)[:200]
        pauza = 60 * 2 ** pokus
        print(f"  ISIR: {chyba}, další pokus za {pauza} s", flush=True)
        time.sleep(pauza)
    raise RuntimeError("ISIR neodpovídá")


def posledni_na_serveru():
    koren = volani(DOTAZ_POSLEDNI)
    return int(text(koren, "cisloPosledniId") or 0)


def zpracuj_akci(data):
    """Z jedné akce vrátí slovník s potřebnými údaji, nebo None, když nenese nic potřebného."""
    r = {k: "" for k in POLE}
    r["id"] = text(data, "id")
    r["zalozeno"] = text(data, "datumZalozeniUdalosti")[:19]
    r["zverejneno"] = text(data, "datumZverejneniUdalosti")[:19]
    r["spis"] = text(data, "spisovaZnacka")
    r["typ"] = text(data, "typUdalosti")
    pozn = text(data, "poznamka")
    if pozn:
        try:
            p = ET.fromstring(html.unescape(pozn).encode("utf-8") if "&lt;" in pozn else pozn.encode("utf-8"))
        except ET.ParseError:
            p = None
        if p is not None:
            r["stav"] = text(p, "druhStavRizeni")
            r["vec_zrusena"] = text(p, "datumVecZrusena")[:10]
            r["udalost_zrusena"] = text(p, "datumUdalostZrusena")[:10]
            r["skonceni"] = text(p, "datumSkonceniVeci")[:10]
            for osoba in (x for x in p.iter() if lokalni(x.tag) == "osoba"):
                role = text(osoba, "druhRoleVRizeni")
                if role != "DLUŽNÍK":
                    continue  # věřitelé, správci apod. se neukládají
                r["role"] = role
                r["druh_osoby"] = text(osoba, "druhOsoby")
                r["ic"] = text(osoba, "ic")
                r["pravni_forma"] = text(osoba, "druhPravniForma")
                adresa = next((x for x in osoba.iter() if lokalni(x.tag) == "adresa"), None)
                if adresa is not None:
                    r["druh_adresy"] = text(adresa, "druhAdresy")
                    r["obec"] = text(adresa, "mesto")
                    r["psc"] = text(adresa, "psc").replace(" ", "")
                    r["okres"] = text(adresa, "okres")
                break
    if r["stav"] or r["role"] or r["vec_zrusena"] or r["udalost_zrusena"] or r["skonceni"]:
        return r
    return None


def zapis_akci(rizeni, r):
    """Promítne akci do souhrnu řízení (idempotentní: opakované zpracování nic nezmění)."""
    if not r["spis"]:
        return
    z = rizeni.get(r["spis"])
    if z is None:
        z = rizeni[r["spis"]] = {k: "" for k in POLE_RIZENI}
        z["spis"] = r["spis"]
    den = r["zalozeno"][:10]
    if den and (not z["prvni_akce"] or den < z["prvni_akce"]):
        z["prvni_akce"] = den
    if r["role"]:
        # první dlužník řízení; u téhož dlužníka se doplňuje a aktualizuje adresa (poslední známá).
        # Akce typu 1 (nová osoba) adresu nenese, typu 2 (adresa) ano – prázdné hodnoty nic nepřepisují.
        if not z["druh_osoby"] or (z["ic"] == r["ic"] and z["druh_osoby"] == r["druh_osoby"]):
            for k in DLUZNIK:
                if r[k]:
                    z[k] = r[k]
    if r["stav"]:
        posledni = z["stavy"].rsplit("|", 1)[-1].split(" ", 1)[-1] if z["stavy"] else ""
        if r["stav"] != posledni:
            z["stavy"] = f"{z['stavy']}|{den} {r['stav']}" if z["stavy"] else f"{den} {r['stav']}"
    for k in ("vec_zrusena", "skonceni"):
        if r[k]:
            z[k] = r[k]


def nacti_rizeni():
    rizeni = {}
    if RIZENI.exists():
        with gzip.open(RIZENI, "rt", newline="", encoding="utf-8") as f:
            for radek in csv.DictReader(f):
                rizeni[radek["spis"]] = radek
    elif AKCE.exists():
        print(f"  ISIR: převádím {AKCE.name} na souhrn řízení", flush=True)
        with open(AKCE, newline="", encoding="utf-8") as f:
            for radek in csv.DictReader(f):
                zapis_akci(rizeni, radek)
    return rizeni


def uloz_rizeni(rizeni, posledni_id):
    """Uloží souhrn atomicky (dočasný soubor + přejmenování) a teprve potom pořadové číslo akce."""
    docasny = RIZENI.with_suffix(".tmp")
    with gzip.open(docasny, "wt", newline="", encoding="utf-8", compresslevel=6) as f:
        w = csv.DictWriter(f, fieldnames=POLE_RIZENI)
        w.writeheader()
        w.writerows(rizeni.values())
    docasny.replace(RIZENI)
    POSLEDNI.write_text(str(posledni_id))


def uloz_stav(**kw):
    STAV.write_text(json.dumps(kw, ensure_ascii=False, indent=2), encoding="utf-8")


def stahuj(interval, max_volani=None, max_minut=None):
    SLOZKA.mkdir(parents=True, exist_ok=True)
    od = int(POSLEDNI.read_text().strip()) if POSLEDNI.exists() else 0
    rizeni = nacti_rizeni()
    if AKCE.exists() and not RIZENI.exists():
        uloz_rizeni(rizeni, od)
    cil = posledni_na_serveru()
    print(f"  ISIR: pokračuji od akce {od:,} ({len(rizeni):,} řízení), poslední na serveru {cil:,}",
          flush=True)
    konec = time.monotonic() + max_minut * 60 if max_minut else None
    n_volani = n_akci = 0
    posledni_datum = ""
    while od < cil and (max_volani is None or n_volani < max_volani) \
            and (konec is None or time.monotonic() < konec):
        zacatek = time.monotonic()
        koren = volani(DOTAZ_ID.format(id=od))
        n_volani += 1
        stav = text(koren, "stav")
        if stav and stav != "OK":
            raise RuntimeError(f"ISIR vrátil stav {stav}: {text(koren, 'popisChyby')}")
        data = [x for x in koren.iter() if lokalni(x.tag) == "data"]
        if not data:
            break
        for d in data:
            r = zpracuj_akci(d)
            if r:
                zapis_akci(rizeni, r)
        n_akci += len(data)
        od = max(int(text(d, "id")) for d in data)
        posledni_datum = text(data[-1], "datumZalozeniUdalosti")[:10]
        if n_volani % ULOZIT_PO == 0:
            uloz_rizeni(rizeni, od)
            print(f"  ISIR: {n_volani:,} volání, akce {od:,} / {cil:,} ({posledni_datum}), "
                  f"{len(rizeni):,} řízení", flush=True)
            uloz_stav(posledni_id=od, cil=cil, posledni_datum=posledni_datum, rizeni=len(rizeni),
                      aktualizovano=datetime.now().isoformat(timespec="seconds"))
        if od >= cil:
            cil = posledni_na_serveru()
        time.sleep(max(0.0, interval - (time.monotonic() - zacatek)))
    uloz_rizeni(rizeni, od)
    uloz_stav(posledni_id=od, cil=cil, posledni_datum=posledni_datum, rizeni=len(rizeni),
              hotovo=od >= cil, aktualizovano=datetime.now().isoformat(timespec="seconds"))
    print(f"  ISIR: konec, {n_volani:,} volání, {n_akci:,} akcí, {len(rizeni):,} řízení; "
          f"poslední akce {od:,} z {cil:,}", flush=True)
    return od >= cil


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--interval", type=float, default=30.0, help="pauza mezi voláními v s (min. 1,2)")
    ap.add_argument("--max-volani", type=int, default=None)
    ap.add_argument("--max-minut", type=float, default=None, help="skončí po daném čase v minutách")
    a = ap.parse_args()
    stahuj(max(a.interval, 1.2), a.max_volani, a.max_minut)


if __name__ == "__main__":
    sys.exit(main())
