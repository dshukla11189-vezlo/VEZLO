import requests, datetime, json
BASE = "https://produce-hub-122.preview.emergentagent.com"
tom = (datetime.datetime.utcnow() + datetime.timedelta(hours=5.5) + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
print("tomorrow IST", tom)
for em in ["tamannamart08@gmail.com", "jameel@gmail.com", "sunil@gmail.com"]:
    r = requests.post(f"{BASE}/api/auth/login", json={"identifier": em, "password": "retailer123"})
    if r.status_code != 200:
        print(em, r.status_code, r.text[:200]); continue
    d = r.json(); tok = d.get("token") or d.get("access_token"); u = d.get("user", {})
    h = {"Authorization": f"Bearer {tok}"}
    rr = requests.get(f"{BASE}/api/retailer-indents", headers=h, params={"retailer_id": u.get("id"), "start_date": tom, "end_date": tom, "limit": 5})
    rows = [x for x in rr.json() if str(x.get("indent_date", ""))[:10] == tom] if rr.status_code == 200 else rr.text[:200]
    print(em, u.get("id"), rr.status_code, [(x["id"], x.get("status"), len(x.get("items", []))) for x in rows] if isinstance(rows, list) else rows)
