"""
Qogita Brand Monitor — cycle runner (Public API v1).

One run checks every brand in BRANDS, one after another:
  1. log in with QOGITA_EMAIL / QOGITA_PASSWORD (website login — only used
     to manage API credentials, per docs.api.qogita.com/authentication)
  2. create a temporary API credential (catalog:read) and get an access token
  3. create ONE product export covering every brand's slugs, poll it every
     10s, download the CSV and split the rows by brand_slug
  4. per brand: compare with its snapshot and post Discord alerts
  5. ALWAYS delete the temporary credential

Why one export: Qogita allows 50 product-export creates per day (and 3 per
minute). One combined export every 30 min = 48/day.

Brand slugs: seeded below, plus discovered automatically by looking up a few
GTINs from each brand's snapshot (GET /v1/buyers/products/{gtin}/ returns
brand.slug). Results are cached in brand_slugs.json.

Alerts (same rules as the old per-brand monitors):
  - New listing (in stock only)
  - Price drop > 5% and > £0.05 (pings @fnf at 25%+)
  - Back in stock

First v1 run per brand ("v1 sync"): prices in the v1 export are the offer's
lowest unit price, which is not the same figure as the old catalog download
("lowest price inc. shipping"). To avoid a flood of false drops, the first
run per brand updates the snapshot silently, then writes v1_synced_<key>.txt.

Never prints secrets or tokens.
"""

import csv
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests

API = "https://api.qogita.com"
QOGITA_EMAIL = os.getenv("QOGITA_EMAIL", "")
QOGITA_PASSWORD = os.getenv("QOGITA_PASSWORD", "")
TEMP_PREFIX = "gha-temp-"

BRANDS = [
    # key, display name, seed export slugs, Discord webhook env var
    {"key": "maybelline",  "name": "Maybelline",  "slugs": ["maybelline", "maybelline-new-york"], "webhook_env": "DISCORD_WEBHOOK_MAYBELLINE"},
    {"key": "loreal",      "name": "L'Oréal",     "slugs": ["l-oreal"],                           "webhook_env": "DISCORD_WEBHOOK_LOREAL"},
    {"key": "rimmel",      "name": "Rimmel",      "slugs": ["rimmel"],                            "webhook_env": "DISCORD_WEBHOOK_RIMMEL"},
    {"key": "mustela",     "name": "Mustela",     "slugs": ["mustela"],                           "webhook_env": "DISCORD_WEBHOOK_MUSTELA"},
    {"key": "swiffer",     "name": "Swiffer",     "slugs": ["swiffer"],                           "webhook_env": "DISCORD_WEBHOOK_SWIFFER"},
    {"key": "vitabiotics", "name": "Vitabiotics", "slugs": ["vitabiotics"],                       "webhook_env": "DISCORD_WEBHOOK_VITABIOTICS"},
    {"key": "maxfactor",   "name": "Max Factor",  "slugs": ["max-factor"],                        "webhook_env": "DISCORD_WEBHOOK_MAXFACTOR"},
]
SLUG_CACHE = "brand_slugs.json"
DISCOVERY_SAMPLES = 8

COLOUR_NEW = 0xE91E8C
COLOUR_BACK = 0x9B59B6
FNF_MENTION = "<@&1019772687528235099>"  # pinged for 25%+ drops

DROP_PCT_MIN = 0.05
DROP_ABS_MIN = 0.05
# If an export returns far fewer in-stock products than the snapshot had,
# treat it as a bad export rather than marking everything out of stock.
MIN_EXPORT_RATIO = 0.5


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def _older_than(iso_ts, seconds):
    """True if iso_ts is more than `seconds` ago (or unknown). Keeps another
    monitor's in-use temporary credential from being deleted."""
    try:
        t = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - t).total_seconds() > seconds
    except (TypeError, ValueError):
        return True


def mask(value):
    if value and os.getenv("GITHUB_ACTIONS"):
        print(f"::add-mask::{value}")


# ---------------------------------------------------------------------------
# AUTH — temporary API credential per cycle
# ---------------------------------------------------------------------------

class QogitaSession:
    def __init__(self):
        self.login_headers = None
        self.cred_id = None
        self.headers = None

    def __enter__(self):
        r = requests.post(f"{API}/auth/login/",
                          json={"email": QOGITA_EMAIL, "password": QOGITA_PASSWORD}, timeout=30)
        r.raise_for_status()
        d = r.json()
        tok = d.get("access_token") or d.get("accessToken") or d.get("access")
        if not tok:
            raise RuntimeError(f"No token in login response (keys: {list(d)})")
        mask(tok)
        self.login_headers = {"Authorization": f"Bearer {tok}"}

        self._cleanup_stale()

        name = f"{TEMP_PREFIX}{os.getenv('GITHUB_RUN_ID', int(time.time()))}"
        r = requests.post(f"{API}/auth/api-credentials/", headers=self.login_headers,
                          json={"name": name, "capabilities": ["catalog:read"]}, timeout=30)
        if not r.ok:
            raise RuntimeError(f"Create credential failed: HTTP {r.status_code} {r.text[:300]}")
        cred = r.json()
        mask(cred.get("clientSecret"))
        self.cred_id = cred["id"]

        t = requests.post(cred["tokenUrl"], auth=(cred["clientId"], cred["clientSecret"]),
                          data={"grant_type": "client_credentials", "scope": cred["tokenScope"]},
                          timeout=30)
        t.raise_for_status()
        at = t.json()["access_token"]
        mask(at)
        self.headers = {"Authorization": f"Bearer {at}"}
        print("Authenticated with temporary API credential")
        return self

    def _cleanup_stale(self):
        try:
            url = f"{API}/auth/api-credentials/"
            while url:
                r = requests.get(url, headers=self.login_headers, timeout=30)
                r.raise_for_status()
                d = r.json()
                items = d.get("results", []) if isinstance(d, dict) else d
                for c in items:
                    if str(c.get("name", "")).startswith(TEMP_PREFIX) and _older_than(c.get("createdAt"), 3600):
                        requests.delete(f"{API}/auth/api-credentials/{c['id']}/",
                                        headers=self.login_headers, timeout=30)
                        print(f"Removed stale temporary credential {c.get('name')}")
                url = d.get("next") if isinstance(d, dict) else None
        except Exception as e:
            print(f"[!] Stale credential cleanup skipped: {e}")

    def __exit__(self, *exc):
        if self.cred_id and self.login_headers:
            try:
                r = requests.delete(f"{API}/auth/api-credentials/{self.cred_id}/",
                                    headers=self.login_headers, timeout=30)
                print(f"Temporary credential deleted (HTTP {r.status_code})")
            except Exception as e:
                print(f"[!] Could not delete temporary credential: {e}")
        return False

    # -- product export -----------------------------------------------------

    def _request(self, method, path, **kw):
        for _ in range(5):
            r = requests.request(method, f"{API}{path}", headers=self.headers, timeout=60, **kw)
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", 30))
                print(f"  rate limited — waiting {wait}s")
                time.sleep(wait)
                continue
            return r
        return r

    def _wait_export(self, eid, max_polls=90):
        for i in range(max_polls):
            time.sleep(10)
            r = self._request("GET", f"/v1/buyers/product-exports/{eid}/")
            if not r.ok:
                print(f"  [{(i+1)*10}s] poll HTTP {r.status_code}")
                continue
            d = r.json()
            status = d.get("status")
            if status == "succeeded":
                return d.get("download_url")
            if status == "failed":
                raise RuntimeError(f"export failed: {d.get('error')}")
        raise RuntimeError("export timed out")

    def brand_slug_for_gtin(self, gtin):
        r = self._request("GET", f"/v1/buyers/products/{gtin}/")
        if r.ok:
            return ((r.json().get("brand") or {}).get("slug")) or None
        return None

    def export_brands(self, slugs):
        """Create one export for all slugs. Returns (download_url, rejected_slugs)."""
        slugs = list(dict.fromkeys(slugs))
        rejected = []
        for attempt in range(6):
            r = self._request("POST", "/v1/buyers/product-exports/", json={"brands": slugs})
            if r.status_code == 422:
                bad = []
                for err in r.json().get("errors", []):
                    m = re.search(r"Unknown values: (.+?)\.?$", err.get("message", ""))
                    if m:
                        bad += [x.strip() for x in m.group(1).split(",")]
                if not bad:
                    raise RuntimeError(f"create export 422: {r.text[:300]}")
                print(f"  dropping unknown slugs: {bad}")
                rejected += bad
                slugs = [x for x in slugs if x not in bad]
                if not slugs:
                    raise RuntimeError("no valid brand slugs left")
                continue
            if r.status_code == 409:
                active = r.json().get("active_export_id")
                print(f"  another export in progress ({active}) — waiting for it")
                if active:
                    try:
                        self._wait_export(active)
                    except Exception:
                        pass
                continue
            if not r.ok:
                raise RuntimeError(f"create export HTTP {r.status_code}: {r.text[:300]}")
            d = r.json()
            if d.get("status") == "succeeded" and d.get("download_url"):
                return d["download_url"], rejected
            return self._wait_export(d["id"]), rejected
        raise RuntimeError("could not create export")


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------

def _int(v):
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return None


def _pence_to_str(v):
    n = _int(v)
    return f"{n / 100:.2f}" if n is not None else ""


def _first_image(v):
    v = (v or "").strip()
    if not v:
        return ""
    if v.startswith("["):
        try:
            arr = json.loads(v)
            return arr[0] if arr else ""
        except Exception:
            pass
    for sep in ("|", ",", " "):
        if sep in v:
            return v.split(sep)[0].strip()
    return v


def parse_export(csv_text):
    products = {}
    for row in csv.DictReader(io.StringIO(csv_text)):
        gtin = (row.get("gtin") or "").strip().lstrip("'")
        if not gtin:
            continue
        total = _int(row.get("total_inventory"))
        products[gtin] = {
            "barcode": gtin,
            "brand_slug": (row.get("brand_slug") or "").strip(),
            "title": (row.get("name") or "").lstrip("'"),
            "brand": row.get("brand_name") or "",
            "category": row.get("category_name") or "",
            "url": row.get("product_url") or "https://www.qogita.com",
            "image": _first_image(row.get("image_urls")),
            "price": _pence_to_str(row.get("lowest_price_amount")),
            "bundle_size": row.get("lowest_price_offer_unit_size") or "",
            "cheapest_stock": _int(row.get("lowest_price_offer_inventory")),
            "stock": total,
            "all_offers": _int(row.get("offer_count")) or 0,
            "is_preorder": (row.get("is_pre_order") or "").lower() == "true",
            "in_stock": (total or 0) > 0,
        }
    return products


# ---------------------------------------------------------------------------
# DISCORD
# ---------------------------------------------------------------------------

def _f(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def vat_price(p):
    f = _f(p)
    return f"{f * 1.2:.2f}" if f is not None else p


def _base_fields(p):
    price = p.get("price", "")
    stock = p.get("stock")
    cs = p.get("cheapest_stock")
    fields = [
        {"name": "🏷️ Brand", "value": p.get("brand") or "-", "inline": True},
        {"name": "📂 Category", "value": p.get("category") or "-", "inline": True},
        {"name": "🔢 GTIN / EAN", "value": f"`{p['barcode']}`", "inline": True},
        {"name": "📊 Total Stock", "value": f"**{stock:,} units**" if stock is not None else "-", "inline": True},
        {"name": "📊 Cheapest Offer Stock", "value": f"{cs:,} units" if cs is not None else "-", "inline": True},
        {"name": "🏭 Sellers", "value": str(p.get("all_offers") or "-"), "inline": True},
    ]
    if p.get("title"):
        fields.append({"name": "🔍 SAS Title", "inline": True, "value":
            f"[Search by title](https://sas.selleramp.com/sas/lookup/?search_term={quote(p['title'])}&sas_cost_price={vat_price(price)})"})
    fields.append({"name": "🔍 SAS EAN", "inline": True, "value":
        f"[Search by barcode](https://sas.selleramp.com/sas/lookup/?search_term={p['barcode']}&sas_cost_price={vat_price(price)})"})
    return fields


def send(webhook, embed, content=None):
    payload = {"embeds": [embed]}
    if content:
        payload["content"] = content
    for _ in range(3):
        try:
            r = requests.post(webhook, json=payload, timeout=15)
            if r.status_code == 429:
                time.sleep(float(r.json().get("retry_after", 5)) + 0.5)
                continue
            r.raise_for_status()
            return
        except Exception as e:
            print(f"  [!] Discord error: {e}")
            return


def _embed(brand, p, title, colour, top_fields):
    e = {
        "title": title[:250],
        "url": p.get("url") or "https://www.qogita.com",
        "color": colour,
        "fields": top_fields + _base_fields(p),
        "timestamp": now_iso(),
        "footer": {"text": f"Qogita {brand['name']} Brand Monitor • qogita.com"},
    }
    if p.get("image"):
        e["thumbnail"] = {"url": p["image"]}
    return e


def price_fields(p):
    price = p.get("price", "")
    return [
        {"name": "💰 Price", "value": f"**£{price}**" if price else "-", "inline": True},
        {"name": "💷 Price (inc. VAT)", "value": f"£{vat_price(price)}" if price else "-", "inline": True},
    ]


def notify_new(brand, webhook, p):
    send(webhook, _embed(brand, p, f"🆕  NEW LISTING — {p['title']}", COLOUR_NEW, price_fields(p)))
    print(f"  NEW: {p['title'][:60]}")


def notify_back(brand, webhook, p):
    send(webhook, _embed(brand, p, f"🟢  BACK IN STOCK — {p['title']}", COLOUR_BACK, price_fields(p)))
    print(f"  BACK IN STOCK: {p['title'][:60]}")


def notify_drop(brand, webhook, p, old_price, pct):
    old_f, new_f = _f(old_price), _f(p["price"])
    colour, tier = (0x00C853, "🔥") if pct >= 0.20 else (0x2ECC71, "💰") if pct >= 0.10 else (0x82E0AA, "💵")
    pct_s = f"{pct * 100:.1f}%"
    top = [
        {"name": "💰 Old Price", "value": f"£{old_price}", "inline": True},
        {"name": "💰 New Price", "value": f"**£{p['price']}**", "inline": True},
        {"name": "📉 Drop", "value": f"↓ £{old_f - new_f:.2f} (**{pct_s}**)", "inline": True},
        {"name": "💷 New Price (inc. VAT)", "value": f"£{vat_price(p['price'])}", "inline": True},
    ]
    send(webhook, _embed(brand, p, f"{tier}  PRICE DROP -{pct_s} — {p['title']}", colour, top),
         content=FNF_MENTION if pct >= 0.25 else None)
    print(f"  PRICE DROP -{pct_s}: {p['title'][:50]}")


# ---------------------------------------------------------------------------
# SNAPSHOT + DIFF
# ---------------------------------------------------------------------------

def load_json(path):
    if os.path.exists(path):
        try:
            with open(path) as f:
                return json.load(f)
        except json.JSONDecodeError as e:
            print(f"  [!] {path} corrupted ({e}) — starting fresh")
            os.rename(path, f"{path}.corrupted.{int(time.time())}")
    return {}


def save_json(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def entry_from(p, old=None):
    old = old or {}
    return {
        "title": p["title"], "url": p["url"], "image": p["image"] or old.get("image", ""),
        "barcode": p["barcode"], "brand": p["brand"] or old.get("brand", ""),
        "category": p["category"] or old.get("category", ""),
        "price": p["price"], "stock": p["stock"], "in_stock": p["in_stock"],
        "last_alerted_price": p.get("last_alerted_price") or old.get("last_alerted_price", ""),
        "first_seen": old.get("first_seen") or now_iso(),
        "last_updated": now_iso(),
    }


def process_brand(brand, products):
    key = brand["key"]
    snap_file = f"snapshot_qogita_{key}_brand.json"
    baseline_flag = f"baseline_done_{key}_brand.txt"
    v1_flag = f"v1_synced_{key}.txt"
    webhook = os.getenv(brand["webhook_env"], "")

    print(f"\n=== {brand['name']} ({', '.join(brand['slugs'])}) ===")

    print(f"  export: {len(products)} products")
    if not products:
        raise RuntimeError("export returned 0 products for this brand — check slugs")

    snapshot = load_json(snap_file)
    silent = not os.path.exists(baseline_flag) or not os.path.exists(v1_flag)
    if not webhook:
        if not silent:
            # Brand added before its Discord webhook: skip quietly instead of failing the cycle
            print(f"  {brand['webhook_env']} not set — skipping alerts for {brand['name']} this run")
            return
        print(f"  {brand['webhook_env']} not set — building the baseline anyway (no alerts on this run)")

    prev_in_stock = sum(1 for v in snapshot.values() if v.get("in_stock"))
    now_in_stock = sum(1 for p in products.values() if p["in_stock"])
    if not silent and prev_in_stock >= 20 and now_in_stock < prev_in_stock * MIN_EXPORT_RATIO:
        raise RuntimeError(f"export looks incomplete ({now_in_stock} in stock vs {prev_in_stock} before) — snapshot left unchanged")

    if silent:
        # Log how v1 prices compare with the old snapshot, for the record.
        ratios = sorted(_f(p["price"]) / _f(snapshot[g]["price"])
                        for g, p in products.items()
                        if g in snapshot and _f(p["price"]) and _f(snapshot[g].get("price")))
        if ratios:
            print(f"  v1 sync: median new/old price ratio {ratios[len(ratios)//2]:.3f} over {len(ratios)} products")
        print("  v1 sync run — updating snapshot silently (no alerts)")

    counts = {"new": 0, "drop": 0, "back": 0}
    for gtin, p in products.items():
        old = snapshot.get(gtin)
        if old is None:
            if not silent and p["in_stock"]:
                notify_new(brand, webhook, p)
                counts["new"] += 1
                time.sleep(1.2)
        elif not silent:
            if not old.get("in_stock", True) and p["in_stock"]:
                notify_back(brand, webhook, p)
                counts["back"] += 1
                time.sleep(1.2)
            else:
                old_f, new_f = _f(old.get("price")), _f(p["price"])
                if old_f and new_f and p["in_stock"]:
                    pct = (old_f - new_f) / old_f
                    if pct > DROP_PCT_MIN and (old_f - new_f) > DROP_ABS_MIN:
                        last = _f(old.get("last_alerted_price"))
                        if last is None or abs(last - new_f) >= 0.01:
                            p["last_alerted_price"] = p["price"]
                            notify_drop(brand, webhook, p, old.get("price"), pct)
                            counts["drop"] += 1
                            time.sleep(1.2)
        snapshot[gtin] = entry_from(p, old)

    # Products no longer in the export are not buyable right now.
    gone = 0
    for gtin, old in snapshot.items():
        if gtin not in products and old.get("in_stock"):
            old["in_stock"] = False
            old["stock"] = 0
            old["last_updated"] = now_iso()
            gone += 1

    save_json(snap_file, snapshot)
    if silent:
        for flag in (baseline_flag, v1_flag):
            if not os.path.exists(flag):
                with open(flag, "w") as f:
                    f.write(now_iso())
    print(f"  done — {counts['new']} new, {counts['drop']} drops, {counts['back']} back in stock, "
          f"{gone} now unavailable, {len(snapshot)} tracked")


def resolve_slugs(session, brands):
    cache = load_json(SLUG_CACHE)
    changed = False
    for b in brands:
        if b["key"] in cache:
            continue
        found = set(b["slugs"])
        snap = load_json(f"snapshot_qogita_{b['key']}_brand.json")
        sample = [g for g, v in snap.items() if v.get("in_stock")][:DISCOVERY_SAMPLES * 3]
        hits = 0
        for g in sample:
            slug = session.brand_slug_for_gtin(g)
            if slug:
                found.add(slug)
                hits += 1
            if hits >= DISCOVERY_SAMPLES:
                break
            time.sleep(1.1)  # 60/min limit
        cache[b["key"]] = sorted(found)
        changed = True
        print(f"  {b['name']}: slugs {cache[b['key']]} (from {hits} product lookups)")
    if changed:
        save_json(SLUG_CACHE, cache)
    for b in brands:
        b["slugs"] = cache[b["key"]]
    return cache


def main():
    if not QOGITA_EMAIL or not QOGITA_PASSWORD:
        sys.exit("QOGITA_EMAIL / QOGITA_PASSWORD must be set")
    only = {s.strip() for s in os.getenv("ONLY_BRANDS", "").split(",") if s.strip()}
    brands = [b for b in BRANDS if not only or b["key"] in only]
    failures = []
    with QogitaSession() as session:
        cache = resolve_slugs(session, brands)
        all_slugs = [s for b in brands for s in b["slugs"]]
        print(f"\nExporting {len(brands)} brands in one export: {all_slugs}")
        url, rejected = session.export_brands(all_slugs)
        if rejected:
            for b in brands:
                b["slugs"] = [s for s in b["slugs"] if s not in rejected]
                cache[b["key"]] = b["slugs"]
            save_json(SLUG_CACHE, cache)
        r = requests.get(url, timeout=300)
        r.raise_for_status()
        rows = parse_export(r.content.decode("utf-8-sig", errors="replace"))
        print(f"Export: {len(rows)} products")

    slug_to_key = {s: b["key"] for b in brands for s in b["slugs"]}
    by_brand = {b["key"]: {} for b in brands}
    for gtin, p in rows.items():
        k = slug_to_key.get(p["brand_slug"])
        if k:
            by_brand[k][gtin] = p

    for brand in brands:
        try:
            process_brand(brand, by_brand[brand["key"]])
        except Exception as e:
            print(f"  [!] {brand['name']} failed: {e}")
            failures.append(brand["name"])
    if failures:
        print(f"\nFailed: {', '.join(failures)}")
        sys.exit(1)
    print("\nCycle complete")


if __name__ == "__main__":
    main()
