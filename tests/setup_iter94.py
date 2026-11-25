import os, sys, json, requests
BASE = "https://produce-hub-122.preview.emergentagent.com"
s = requests.Session()
r = s.post(f"{BASE}/api/auth/login", json={"identifier": "admin@freshflow.com", "password": "admin123"})
tok = r.json().get("access_token") or r.json().get("token")
s.headers["Authorization"] = f"Bearer {tok}"
cmd = sys.argv[1]
if cmd == "info":
    rets = s.get(f"{BASE}/api/retailers").json()
    rets = rets if isinstance(rets, list) else rets.get("retailers", [])
    for x in rets[:400]:
        if "Bagwan" in (x.get("company_name") or ""):
            print("RET", x["id"], x.get("company_name"), x.get("status"))
    prods = s.get(f"{BASE}/api/products").json()
    prods = prods if isinstance(prods, list) else prods.get("products", [])
    for p in prods[:3]:
        print("PROD", p["id"], p["name"], json.dumps(p.get("variants") or p.get("packaging_ids") or p.get("packagings"))[:300])
    for d in sys.argv[2:]:
        u = s.get(f"{BASE}/api/dispatch-plans/uninvoiced-for-date?date={d}")
        print("UNINV", d, u.status_code, len((u.json() or {}).get("lines", [])) if u.ok else u.text[:200])
elif cmd == "list":
    rid, d = sys.argv[2], sys.argv[3]
    r = s.get(f"{BASE}/api/retailer-indents", params={"retailer_id": rid, "start_date": d, "end_date": d})
    data = r.json(); data = data if isinstance(data, list) else data.get("indents", data)
    for i in data:
        if str(i.get("indent_date"))[:10] == d and i.get("retailer_id") == rid:
            print("IND", i["id"], i["status"], [(x["product_name"], x.get("variant_name"), x["quantity"]) for x in i["items"]])
elif cmd == "create":
    rid, d, pid, pname = sys.argv[2:6]
    r = s.post(f"{BASE}/api/retailer-indents", json={"retailer_id": rid, "indent_date": d, "items": [{"product_id": pid, "product_name": pname, "variant_id": "", "variant_name": "Kg", "quantity": 3}]})
    print(r.status_code, r.text[:400])
elif cmd == "delete":
    for iid in sys.argv[2:]:
        r = s.delete(f"{BASE}/api/retailer-indents/{iid}")
        print("DEL", iid, r.status_code, r.text[:150])
