"""
Qogita supplier scan — one-off scan of a single supplier's inventory.

1. Log in with the same temporary API credential flow as the brand cycle
2. Create ONE offer export (one row per offer, with supplier_id), download it
3. Keep only rows for SUPPLIER_ID that are in stock and not pre-order
4. Look up each GTIN's name/brand/image (GET /v1/buyers/products/{gtin}/, 60/min)
5. Post each product to DISCORD_WEBHOOK_SUPPLIER_SCAN in the Qogita alert format.
   The check-leads bot watches that channel, runs Keepa with its filters and
   forwards the passes (with the 180-day graph) to the check-leads channel.

Without DISCORD_WEBHOOK_SUPPLIER_SCAN it only prints a summary (dry run).
Prices: Qogita prices are ex VAT; the cheapest reachable MOV tier is used.
"""
import csv, gzip, io, os, sys, time
from urllib.parse import quote

import requests

import qogita_brand_cycle as qc   # reuse login / credential handling

SUPPLIER_ID = (os.getenv("SUPPLIER_ID") or "").strip().upper()
WEBHOOK     = os.getenv("DISCORD_WEBHOOK_SUPPLIER_SCAN", "")
MAX_POSTS   = int(os.getenv("MAX_POSTS", "0") or 0)    # 0 = no cap
START_DELAY = int(os.getenv("START_DELAY", "180") or 0) # time to add the channel to the bot
TIERS = ["price_at_mov_500", "price_at_mov_1500", "price_at_mov_5000",
         "price_at_mov_10000", "price_at_mov_15000"]
COLOUR = 0x3498DB


def offer_export(session):
    body = {"currency": "GBP"}
    for _ in range(10):
        r = session._request("POST", "/v1/buyers/offer-exports/", json=body)
        if r.status_code == 409:
            active = r.json().get("active_export_id")
            print(f"  another offer export running ({active}) — waiting")
            time.sleep(15)
            continue
        if not r.ok:
            raise RuntimeError(f"create offer export HTTP {r.status_code}: {r.text[:300]}")
        eid = r.json()["id"]
        print(f"Offer export {eid} created")
        for _ in range(180):                      # up to 30 min
            time.sleep(10)
            g = session._request("GET", f"/v1/buyers/offer-exports/{eid}/")
            d = g.json()
            st = d.get("status")
            if st == "succeeded":
                return d["download_url"]
            if st == "failed":
                raise RuntimeError(f"offer export failed: {d.get('error')}")
        raise RuntimeError("offer export timed out")
    raise RuntimeError("could not start offer export")


def download_csv(url):
    r = requests.get(url, timeout=600)
    r.raise_for_status()
    raw = r.content
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return raw.decode("utf-8-sig", errors="replace")


def supplier_rows(csv_text):
    rows, suppliers = [], set()
    for row in csv.DictReader(io.StringIO(csv_text)):
        sid = (row.get("supplier_id") or "").strip().upper()
        suppliers.add(sid)
        if sid != SUPPLIER_ID:
            continue
        inv = qc._int(row.get("inventory")) or 0
        if inv <= 0 or (row.get("is_pre_order") or "").lower() == "true":
            continue
        cents = next((qc._int(row.get(t)) for t in TIERS if qc._int(row.get(t))), None)
        if not cents:
            continue
        rows.append({
            "gtin": (row.get("gtin") or "").strip().lstrip("'"),
            "price": f"{cents / 100:.2f}",
            "currency": row.get("currency") or "",
            "unit_size": row.get("unit_size") or "1",
            "inventory": inv,
            "traceable": (row.get("is_traceable") or "").lower() == "true",
            "tier": next(t for t in TIERS if qc._int(row.get(t))),
        })
    return rows, len(suppliers)


def product_info(session, gtin):
    r = session._request("GET", f"/v1/buyers/products/{gtin}/")
    time.sleep(1.05)                          # 60 requests / minute
    if not r.ok:
        return {}
    d = r.json()
    imgs = d.get("images") or d.get("image_urls") or []
    img = imgs[0] if isinstance(imgs, list) and imgs else (d.get("image_url") or "")
    if isinstance(img, dict):
        img = img.get("url", "")
    return {
        "title": d.get("name") or d.get("title") or "",
        "brand": ((d.get("brand") or {}).get("name") if isinstance(d.get("brand"), dict) else d.get("brand")) or "",
        "category": ((d.get("category") or {}).get("name") if isinstance(d.get("category"), dict) else d.get("category")) or "",
        "image": img,
        "url": d.get("url") or d.get("product_url") or f"https://www.qogita.com/search/?q={gtin}",
    }


def embed_for(p):
    price, inc = p["price"], f"{float(p['price']) * 1.2:.2f}"
    title = p.get("title") or p["gtin"]
    tier = p["tier"].replace("price_at_mov_", "€")
    fields = [
        {"name": "💰 New Price", "value": f"**£{price}**", "inline": True},
        {"name": "💷 Price (inc. VAT)", "value": f"£{inc}", "inline": True},
        {"name": "🔢 GTIN / EAN", "value": f"`{p['gtin']}`", "inline": True},
        {"name": "🏷️ Brand", "value": p.get("brand") or "-", "inline": True},
        {"name": "📦 Pack Size", "value": str(p["unit_size"]), "inline": True},
        {"name": "📊 Supplier Stock", "value": f"{p['inventory']:,} units", "inline": True},
        {"name": "🧾 Price Tier", "value": f"order ≥ {tier}", "inline": True},
        {"name": "📑 Traceable", "value": "✅" if p["traceable"] else "—", "inline": True},
        {"name": "🔍 SAS EAN", "inline": True, "value":
            f"[Search by barcode](https://sas.selleramp.com/sas/lookup/?search_term={p['gtin']}&sas_cost_price={inc})"},
    ]
    e = {
        "title": f"🏭  SUPPLIER {SUPPLIER_ID} — {title}"[:250],
        "url": p.get("url") or "https://www.qogita.com",
        "color": COLOUR,
        "fields": fields,
        "timestamp": qc.now_iso(),
        "footer": {"text": f"Qogita Supplier {SUPPLIER_ID} Scan • qogita.com"},
    }
    if p.get("image"):
        e["thumbnail"] = {"url": p["image"]}
    return e


def main():
    if not SUPPLIER_ID:
        sys.exit("SUPPLIER_ID must be set")
    with qc.QogitaSession() as session:
        url = offer_export(session)
        text = download_csv(url)
        rows, n_suppliers = supplier_rows(text)
        print(f"Offer export covers {n_suppliers} suppliers; "
              f"{SUPPLIER_ID}: {len(rows)} in-stock offers")
        if not rows:
            print("Nothing to post — check the supplier ID")
            return
        if not WEBHOOK:
            print("DRY RUN (DISCORD_WEBHOOK_SUPPLIER_SCAN not set). Sample:")
            for p in rows[:15]:
                print(f"  {p['gtin']}  £{p['price']} {p['currency']}  x{p['unit_size']}  stock {p['inventory']}")
            prices = sorted(float(p["price"]) for p in rows)
            print(f"Price range £{prices[0]:.2f}–£{prices[-1]:.2f}, median £{prices[len(prices)//2]:.2f}")
            return
        todo = rows[:MAX_POSTS] if MAX_POSTS else rows
        requests.post(WEBHOOK, json={"content":
            f"🏭 **Qogita supplier {SUPPLIER_ID} scan** — {len(todo)} in-stock products coming "
            f"in {START_DELAY // 60} min. The check-leads bot will Keepa-check each one."}, timeout=15)
        time.sleep(START_DELAY)
        for i, p in enumerate(todo, 1):
            p.update(product_info(session, p["gtin"]))
            qc.send(WEBHOOK, embed_for(p))
            if i % 25 == 0:
                print(f"  posted {i}/{len(todo)}")
            time.sleep(2.5)                   # pace for the bot's Keepa lookups
        print(f"Posted {len(todo)} products for supplier {SUPPLIER_ID}")


if __name__ == "__main__":
    main()
