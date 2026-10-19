import requests, datetime, json
BASE = "https://produce-hub-122.preview.emergentagent.com"
tom = (datetime.datetime.now() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
r = requests.post(f"{BASE}/api/auth/login", json={"identifier": "tamannamart08@gmail.com", "password": "retailer123"})
tok = r.json().get("token") or r.json().get("access_token")
h = {"Authorization": f"Bearer {tok}"}
cat = requests.get(f"{BASE}/api/retailer-catalogue?include_images=false", headers=h).json()
cat = cat if isinstance(cat, list) else cat.get("items", cat.get("products", []))
items = []
for c in cat:
    vs = [v for v in (c.get("variants") or []) if not str(v).startswith("unit_")]
    if vs and c.get("show_on_portal") and len(items) < 3:
        items.append({"product_id": c["product_id"], "product_name": c["product_name"], "variant_id": vs[0], "quantity": 2})
print(json.dumps(items, indent=1))
p = requests.post(f"{BASE}/api/retailer-indents", headers=h, json={"indent_date": tom, "items": items, "remarks": "TEST_edit_mode"})
print(p.status_code, p.text[:400])
