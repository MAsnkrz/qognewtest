"""
One-off probe for the Qogita Public API v1 (docs.api.qogita.com).

Uses the existing QOGITA_EMAIL / QOGITA_PASSWORD secrets to:
  1. log in (website login token — only used for credential management)
  2. clean up any leftover temporary credentials from earlier runs
  3. create a temporary API credential with catalog:read
  4. exchange it for an access token (client_credentials grant)
  5. create a product export for each test brand slug, poll it, and print
     the CSV header + a few rows + row count
  6. ALWAYS delete the temporary credential at the end

Never prints the client secret or any token.
"""
import csv, io, os, sys, time
import requests

API = "https://api.qogita.com"
EMAIL = os.environ.get("QOGITA_EMAIL", "")
PASSWORD = os.environ.get("QOGITA_PASSWORD", "")
SLUGS = [s.strip() for s in os.environ.get("PROBE_SLUGS", "maybelline,maybelline-new-york").split(",") if s.strip()]
TEMP_PREFIX = "gha-temp-"


def mask(value):
    if value and os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{value}")


def login():
    r = requests.post(f"{API}/auth/login/", json={"email": EMAIL, "password": PASSWORD}, timeout=30)
    print(f"login: HTTP {r.status_code}")
    r.raise_for_status()
    d = r.json()
    tok = d.get("access_token") or d.get("accessToken") or d.get("access")
    if not tok:
        sys.exit(f"no token in login response; keys={list(d.keys())}")
    mask(tok)
    return {"Authorization": f"Bearer {tok}"}


def list_credentials(h):
    out, url = [], f"{API}/auth/api-credentials/"
    while url:
        r = requests.get(url, headers=h, timeout=30)
        r.raise_for_status()
        d = r.json()
        items = d.get("results", d) if isinstance(d, dict) else d
        out.extend(items)
        url = d.get("next") if isinstance(d, dict) else None
    return out


def delete_credential(h, cid):
    r = requests.delete(f"{API}/auth/api-credentials/{cid}/", headers=h, timeout=30)
    print(f"delete credential {cid}: HTTP {r.status_code}")


def main():
    if not EMAIL or not PASSWORD:
        sys.exit("QOGITA_EMAIL / QOGITA_PASSWORD not set")

    h = login()

    creds = list_credentials(h)
    print(f"existing credentials: {len(creds)} -> {[c.get('name') for c in creds]}")
    for c in creds:
        if str(c.get("name", "")).startswith(TEMP_PREFIX):
            delete_credential(h, c["id"])

    name = f"{TEMP_PREFIX}{os.environ.get('GITHUB_RUN_ID', int(time.time()))}"
    r = requests.post(f"{API}/auth/api-credentials/", headers=h,
                      json={"name": name, "capabilities": ["catalog:read"]}, timeout=30)
    print(f"create credential: HTTP {r.status_code}")
    if not r.ok:
        print(r.text[:500])
        sys.exit(1)
    cred = r.json()
    mask(cred.get("clientSecret"))
    cred_id = cred["id"]
    print(f"temp credential {name} created; tokenUrl={cred.get('tokenUrl')}")

    try:
        t = requests.post(cred["tokenUrl"], auth=(cred["clientId"], cred["clientSecret"]),
                          data={"grant_type": "client_credentials", "scope": cred["tokenScope"]}, timeout=30)
        print(f"token exchange: HTTP {t.status_code}")
        t.raise_for_status()
        at = t.json()["access_token"]
        mask(at)
        ah = {"Authorization": f"Bearer {at}"}

        acct = requests.get(f"{API}/v1/buyers/account/", headers=ah, timeout=30)
        print(f"account: HTTP {acct.status_code} {acct.text[:400] if acct.ok else acct.text[:200]}")

        for slug in SLUGS:
            print(f"\n=== export brands=[{slug!r}] ===")
            e = requests.post(f"{API}/v1/buyers/product-exports/", headers=ah, json={"brands": [slug]}, timeout=30)
            print(f"create export: HTTP {e.status_code} {e.text[:300]}")
            if e.status_code == 409:
                eid = e.json().get("active_export_id")
            elif e.ok:
                eid = e.json()["id"]
            else:
                continue
            url = None
            for i in range(60):
                time.sleep(10)
                p = requests.get(f"{API}/v1/buyers/product-exports/{eid}/", headers=ah, timeout=30)
                d = p.json()
                print(f"  [{(i+1)*10}s] {d.get('status')}")
                if d.get("status") == "succeeded":
                    url = d.get("download_url")
                    break
                if d.get("status") == "failed":
                    print(f"  failed: {d.get('error')}")
                    break
            if not url:
                continue
            f = requests.get(url, timeout=120)
            text = f.content.decode("utf-8-sig")
            rows = list(csv.reader(io.StringIO(text)))
            print(f"  rows: {len(rows)-1}")
            print(f"  header: {rows[0] if rows else None}")
            for row in rows[1:4]:
                print(f"  row: {row}")
    finally:
        delete_credential(h, cred_id)


if __name__ == "__main__":
    main()
