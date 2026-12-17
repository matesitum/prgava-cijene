#!/usr/bin/env python3
"""
Cijene za grad Split
====================

Skida najnoviju dnevnu arhivu s https://api.cijene.dev (besplatno, bez registracije,
samo za nekomercijalnu upotrebu), izdvaja trgovine u gradu Splitu (poštanski broj 21000) i za svaki proizvod sprema
najnižu i najvišu cijenu po trgovačkom lancu te trgovinu (adresu) s najnižom cijenom.

Rezultat:
  OUT/meta.json  - datum arhive, vrijeme obrade, popis lanaca i broj trgovina
  OUT/data.json  - proizvodi i cijene (kompaktni format, vidi dolje)

Format data.json:
  {
    "date": "2026-12-16",
    "chains": ["konzum", "lidl", ...],
    "stores": [[indeks_lanca, "adresa"], ...],
    "p": [
      [ean, naziv, marka, kolicina, [[indeks_lanca, min, trgovine] ili [indeks_lanca, min, trgovine, max, akcija(0/1)], ...]],
      ...
    ]
  }

  "trgovine" = gdje je ta najniža cijena:
    broj      -> samo u jednoj trgovini (indeks u "stores")
    "*"       -> u svim trgovinama tog lanca u Splitu
    "hex"     -> u više trgovina: bitovi redom po trgovinama tog lanca u "stores"
                 (bit 0 = prva trgovina lanca na popisu, bit 1 = druga, ...)

Pokretanje:  python build.py OUT_FOLDER  [--zip lokalna_arhiva.zip]
Podaci: Cijene API (https://cijene.dev), dnevne arhive.
"""
import csv
import io
import json
import os
import sys
import tempfile
import time
import urllib.request
import zipfile

LIST_URL = "https://api.cijene.dev/v0/list"
SPLIT_ZIP = "21000"  # grad Split
REGION = "Split"

# Lanci koji nisu dućani za svakodnevnu kupnju (benzinske, kiosci) - izostavljamo ih
SKIP_CHAINS = {"ina", "petrol", "tifon", "shell", "tisak", "inovine", "petcentar", "pet_centar", "zoocity"}

csv.field_size_limit(10_000_000)


def in_region(row):
    z = (row.get("zipcode") or "").strip().replace(" ", "")
    if z:
        return z == SPLIT_ZIP
    city = " ".join((row.get("city") or "").lower().replace(",", " ").split())
    if city:
        return city == "split"
    addr = " " + " ".join((row.get("address") or "").lower().replace(",", " ").split()) + " "
    return " split " in addr


def store_label(row):
    addr = " ".join((row.get("address") or "").split())
    city = " ".join((row.get("city") or "").split())
    if addr and city and city.lower() not in addr.lower():
        return f"{addr}, {city}"
    return addr or city or row.get("store_id", "")


UNITS = {"kg", "g", "l", "ml", "kom", "cl", "dl", "m"}


def clean_qty(q, u):
    q = (q or "").strip().replace(",", ".")
    u = (u or "").strip().lower()
    if not q or u not in UNITS:
        return ""
    try:
        n = float(q)
    except ValueError:
        return ""
    if n <= 0:
        return ""
    if u == "kg" and n < 1:
        n, u = n * 1000, "g"
    if u == "l" and n < 1:
        n, u = n * 1000, "ml"
    return (f"{n:g} {u}")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def fetch_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "prgava-cijene/1.0 (obiteljska aplikacija, nekomercijalno)"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def download(url, path):
    req = urllib.request.Request(url, headers={"User-Agent": "prgava-cijene/1.0 (obiteljska aplikacija, nekomercijalno)"})
    with urllib.request.urlopen(req, timeout=600) as r, open(path, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)


def to_price(v):
    v = (v or "").strip().replace(",", ".")
    if not v:
        return None
    try:
        p = float(v)
    except ValueError:
        return None
    return p if 0 < p < 100000 else None


def read_csv(zf, name):
    with zf.open(name) as raw:
        yield from csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8", newline=""))


def process(zip_path, archive_date):
    zf = zipfile.ZipFile(zip_path)
    names = set(zf.namelist())
    chains = sorted({n.split("/")[0] for n in names if n.endswith("/stores.csv")})
    log("Lanci u arhivi:", len(chains))

    chain_list = []          # kodovi lanaca s barem jednom trgovinom u županiji
    store_counts = {}
    store_list = []          # [indeks_lanca, adresa]
    products = {}            # ean -> {"name", "brand", "qty", "prices": {chain_idx: [min, max, special, n]}}

    for chain in chains:
        if chain in SKIP_CHAINS:
            continue
        sp, pp, cp = f"{chain}/stores.csv", f"{chain}/products.csv", f"{chain}/prices.csv"
        if not (sp in names and pp in names and cp in names):
            continue

        all_stores = list(read_csv(zf, sp))
        region_rows = [row for row in all_stores if in_region(row)]
        stores = {row["store_id"] for row in region_rows}
        no_zip = sum(1 for row in all_stores if not (row.get("zipcode") or "").strip())
        log(f"{chain}: ukupno {len(all_stores)} trgovina, bez poštanskog broja {no_zip}, u Splitu {len(stores)}")
        if not stores:
            continue
        chain_idx_next = len(chain_list)
        first_store = len(store_list)
        local_idx = {}       # store_id -> redni broj trgovine unutar lanca
        for row in region_rows:
            local_idx[row["store_id"]] = len(store_list) - first_store
            store_list.append([chain_idx_next, store_label(row)])
        n_chain_stores = len(region_rows)

        # najniža / najviša cijena po proizvodu u trgovinama županije
        agg = {}
        for row in read_csv(zf, cp):
            if row.get("store_id") not in stores:
                continue
            if (row.get("available") or "").strip() == "0":
                continue
            regular = to_price(row.get("price"))
            special = to_price(row.get("special_price"))
            eff = special if special is not None and (regular is None or special < regular) else regular
            if eff is None:
                continue
            eff = round(eff, 2)
            is_special = 1 if (special is not None and eff == round(special, 2)) else 0
            bit = 1 << local_idx[row["store_id"]]
            a = agg.get(row["product_id"])
            if a is None:
                # [min, max, akcija, broj trgovina, bitovi trgovina s najnižom cijenom]
                agg[row["product_id"]] = [eff, eff, is_special, 1, bit]
            else:
                if eff < a[0]:
                    a[0], a[2], a[4] = eff, is_special, bit
                elif eff == a[0]:
                    a[2] |= is_special
                    a[4] |= bit
                if eff > a[1]:
                    a[1] = eff
                a[3] += 1
        if not agg:
            del store_list[len(store_list) - len(region_rows):]
            continue

        all_bits = (1 << n_chain_stores) - 1
        idx = len(chain_list)
        chain_list.append(chain)
        store_counts[chain] = len(stores)

        for row in read_csv(zf, pp):
            a = agg.get(row.get("product_id"))
            if a is None:
                continue
            ean = (row.get("barcode") or "").strip() or f"{chain}:{row['product_id']}"
            name = " ".join((row.get("name") or "").split())
            brand = " ".join((row.get("brand") or "").split())
            qty = clean_qty(row.get("quantity"), row.get("unit"))
            p = products.get(ean)
            if p is None:
                p = products[ean] = {"name": name, "brand": brand, "qty": qty, "prices": {}}
            else:
                # zadrži najopisniji naziv (lanci različito skraćuju nazive)
                if len(name) > len(p["name"]) and not name.isupper():
                    p["name"] = name
                if not p["brand"] and brand:
                    p["brand"] = brand
                if not p["qty"] and qty:
                    p["qty"] = qty
            mn, mx = a[0], a[1]
            bits = a[4]
            if bits == all_bits:
                where = "*"                                   # u svim trgovinama lanca u Splitu
            elif bits & (bits - 1) == 0:
                where = first_store + bits.bit_length() - 1   # jedna trgovina
            else:
                where = format(bits, "x")                     # više trgovina
            # kompaktno: [lanac, min, trgovine] ili [lanac, min, trgovine, max, akcija]
            p["prices"][idx] = [mn, where] if (mx == mn and not a[2]) else [mn, where, mx, a[2]]
        log(f"{chain}: {len(stores)} trgovina, {len(agg)} proizvoda")

    rows = []
    for ean, p in products.items():
        prices = sorted(([i] + v for i, v in p["prices"].items()), key=lambda x: x[1])
        brand = p["brand"] if p["brand"] and p["brand"].lower() not in p["name"].lower() else ""
        rows.append([ean, p["name"], brand, p["qty"], prices])
    # proizvodi koji se prodaju u više lanaca prvi (korisniji za usporedbu)
    rows.sort(key=lambda r: (-len(r[4]), r[1].lower()))

    data = {"date": archive_date, "region": REGION, "chains": chain_list, "stores": store_list, "p": rows}
    meta = {
        "date": archive_date,
        "built": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "region": REGION,
        "chains": chain_list,
        "stores": store_counts,
        "products": len(rows),
        "source": "Cijene API (https://cijene.dev), dnevne arhive, nekomercijalna upotreba",
    }
    return data, meta


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    out = sys.argv[1]
    os.makedirs(out, exist_ok=True)
    local_zip = sys.argv[sys.argv.index("--zip") + 1] if "--zip" in sys.argv else None

    if local_zip:
        zip_path = local_zip
        archive_date = os.path.basename(local_zip).replace(".zip", "")
    else:
        lst = fetch_json(LIST_URL)
        archives = lst.get("archives", lst) if isinstance(lst, dict) else lst
        latest = max(archives, key=lambda a: a["date"])
        archive_date = latest["date"]
        log(f"Preuzimam arhivu {archive_date} ({latest.get('size', 0) / 1e6:.0f} MB)")
        zip_path = os.path.join(tempfile.gettempdir(), f"cijene-{archive_date}.zip")
        download(latest["url"], zip_path)

    data, meta = process(zip_path, archive_date)
    with open(os.path.join(out, "data.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    with open(os.path.join(out, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    size = os.path.getsize(os.path.join(out, "data.json")) / 1e6
    log(f"Gotovo: {meta['products']} proizvoda, {len(meta['chains'])} lanaca, data.json {size:.1f} MB")
    if not data["p"]:
        log("GREŠKA: nema podataka za županiju")
        sys.exit(1)


if __name__ == "__main__":
    main()
