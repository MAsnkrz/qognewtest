"""
Qogita Full Catalog Deep Drop — cycle runner (Public API v1).

Runs separately from the brand cycle (triggered every 3 hours by the
Cloudflare Worker "qogita-webhook-receiver"). One run:
  1. temporary API credential (same as qogita_brand_cycle.py)
  2. ONE product export with no filters = every product you can buy
  3. compare each product's lowest price with the last run and post a
     Discord alert ONLY for drops of 50%+ (and at least £0.05)

Snapshot: fullcatalog_v1/prices.json — kept in the GitHub Actions cache,
not committed to git (it is large and changes every run).
First run (no snapshot) is a silent baseline.

Export budget: Qogita allows 50 export creates per day, shared with the
brand cycle. Every 3 hours = 8/day.
"""

import os
import sys
import time

import requests

import qogita_brand_cycle as bc

SNAP_DIR = "fullcatalog_v1"
SNAP_FILE = os.path.join(SNAP_DIR, "prices.json")
WEBHOOK = os.getenv("DISCORD_WEBHOOK_FULLCATALOG_DEEPDROP", "")

MIN_DROP_PCT = 0.50
MAX_DROP_PCT = 1.00      # ignore "100%" drops (price missing / zero)
MIN_ABS_DROP = 0.05      # £
MAX_ALERTS_PER_RUN = 40  # safety cap against a bad export flooding Discord
MIN_EXPORT_RATIO = 0.5   # skip the run if the export is less than half the usual size

COLOUR_DEEP_DROP = 0xFF0066


def export_all(session):
    """Create one unfiltered product export and return its download URL."""
    for _ in range(4):
        r = session._request("POST", "/v1/buyers/product-exports/", json={})
        if r.status_code == 409:
            active = r.json().get("active_export_id")
            print(f"  another export in progress ({active}) — waiting for it")
            if active:
                try:
                    session._wait_export(active)
                except Exception:
                    pass
            continue
        if not r.ok:
            raise RuntimeError(f"create export HTTP {r.status_code}: {r.text[:300]}")
        d = r.json()
        if d.get("status") == "succeeded" and d.get("download_url"):
            return d["download_url"]
        return session._wait_export(d["id"], max_polls=120)  # up to 20 min
    raise RuntimeError("could not create export (409 persisted)")


def notify_deep_drop(p, old_price, pct):
    old_f, new_f = bc._f(old_price), bc._f(p["price"])
    pct_s = f"{pct * 100:.1f}%"
    fields = [
        {"name": "💰 Old Price", "value": f"£{old_price}", "inline": True},
        {"name": "💰 New Price", "value": f"**£{p['price']}**", "inline": True},
        {"name": "📉 Drop", "value": f"↓ £{old_f - new_f:.2f} (**{pct_s}**)", "inline": True},
        {"name": "💷 New Price (inc. VAT)", "value": f"£{bc.vat_price(p['price'])}", "inline": True},
    ] + bc._base_fields(p)
    embed = {
        "title": f"🚨  DEEP PRICE DROP -{pct_s} — {p['title']}"[:250],
        "url": p.get("url") or "https://www.qogita.com",
        "color": COLOUR_DEEP_DROP,
        "fields": fields,
        "timestamp": bc.now_iso(),
        "footer": {"text": "Qogita Full Catalog Deep Drop Monitor • qogita.com"},
    }
    if p.get("image"):
        embed["thumbnail"] = {"url": p["image"]}
    bc.send(WEBHOOK, embed)
    print(f"  DEEP DROP -{pct_s}: {p['title'][:60]}  £{old_price} -> £{p['price']}")


def main():
    if not bc.QOGITA_EMAIL or not bc.QOGITA_PASSWORD:
        sys.exit("QOGITA_EMAIL / QOGITA_PASSWORD must be set")
    if not WEBHOOK:
        sys.exit("DISCORD_WEBHOOK_FULLCATALOG_DEEPDROP must be set")

    with bc.QogitaSession() as session:
        print("Exporting the full catalogue...")
        t0 = time.time()
        url = export_all(session)
        print(f"  export ready in {time.time() - t0:.0f}s — downloading")
        r = requests.get(url, timeout=600)
        r.raise_for_status()
        print(f"  downloaded {len(r.content) / 1e6:.1f} MB")
        rows = bc.parse_export(r.content.decode("utf-8-sig", errors="replace"))
    print(f"Export: {len(rows)} products")
    if not rows:
        sys.exit("export returned 0 products")

    os.makedirs(SNAP_DIR, exist_ok=True)
    snap = bc.load_json(SNAP_FILE)   # {gtin: [price_str, last_alerted_price_str]}
    baseline = not snap

    if not baseline and len(rows) < len(snap) * MIN_EXPORT_RATIO:
        sys.exit(f"export looks incomplete ({len(rows)} vs {len(snap)} last time) — snapshot left unchanged")

    alerts = []
    for gtin, p in rows.items():
        old = snap.get(gtin)
        new_f = bc._f(p["price"])
        if old and not baseline and p["in_stock"] and new_f:
            old_price, last_alert = old[0], old[1] if len(old) > 1 else ""
            old_f = bc._f(old_price)
            if old_f:
                pct = (old_f - new_f) / old_f
                if MIN_DROP_PCT <= pct < MAX_DROP_PCT and (old_f - new_f) >= MIN_ABS_DROP \
                        and bc._f(last_alert) != new_f:
                    alerts.append((pct, p, old_price))
        if new_f:
            last = (old[1] if old and len(old) > 1 else "")
            snap[gtin] = [p["price"], last]

    alerts.sort(key=lambda a: -a[0])
    for i, (pct, p, old_price) in enumerate(alerts):
        snap[p["barcode"]][1] = p["price"]
        if i < MAX_ALERTS_PER_RUN:
            notify_deep_drop(p, old_price, pct)
            time.sleep(1.2)
    if len(alerts) > MAX_ALERTS_PER_RUN:
        print(f"  [!] {len(alerts) - MAX_ALERTS_PER_RUN} more deep drops not posted (cap {MAX_ALERTS_PER_RUN})")

    bc.save_json(SNAP_FILE, snap)
    if baseline:
        print(f"Baseline saved — {len(snap)} products (no alerts on the first run)")
    else:
        print(f"Done — {len(alerts)} deep drops, {len(snap)} products tracked")


if __name__ == "__main__":
    main()
