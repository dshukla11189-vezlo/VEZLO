# Soft-delete / Recently Deleted / Restore regression tests for retailer indents
import os
import time
import uuid
import pytest
import requests
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
mdb = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]

TEST_REMARK = "TEST_SOFTDEL_RESTORE"


def _login(identifier, password):
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"identifier": identifier, "password": password})
    if r.status_code != 200:
        return None
    return r.json()["token"]


@pytest.fixture(scope="module")
def admin_h():
    t = _login("admin@freshflow.com", "admin123")
    assert t, "admin login failed"
    return {"Authorization": f"Bearer {t}"}


@pytest.fixture(scope="module")
def retailer_h():
    for ident in ("tamannamart08@gmail.com", "jameel@gmail.com", "sunil@gmail.com"):
        t = _login(ident, "retailer123")
        if t:
            return {"Authorization": f"Bearer {t}"}
    pytest.skip("No retailer login")


@pytest.fixture(scope="module")
def ft_h():
    for ident in ("ayaz.shaikh2025@gmail.com", "gauravkangiri@gmail.com", "patoledev4@gmail.com"):
        t = _login(ident, "fieldteam123")
        if t:
            return {"Authorization": f"Bearer {t}"}
    pytest.skip("No field-team login")


@pytest.fixture(scope="module")
def staff_h():
    for ident in ("vanitachopade99@gmail.com", "samrathsalunke2@gmail.com"):
        t = _login(ident, "staff123")
        if t:
            return {"Authorization": f"Bearer {t}"}
    pytest.skip("No staff login")


@pytest.fixture(scope="module")
def retailer_id():
    u = mdb.users.find_one({"role": "retailer", "status": {"$ne": "churned"}}, {"_id": 0, "id": 1})
    return u["id"]


@pytest.fixture(scope="module")
def good_item():
    pkg_ids = {p["id"] for p in mdb.qc_packaging.find({}, {"_id": 0, "id": 1}) if p.get("id")}
    for c in mdb.retailer_catalogue.find({"variants.0": {"$exists": True}}, {"_id": 0}):
        for v in c["variants"]:
            if v in pkg_ids:
                return {"product_id": c["product_id"], "product_name": c.get("product_name", "P"),
                        "variant_id": v, "variant_name": "TEST_good", "quantity": 2}
    pytest.skip("No resolvable catalogue item")


def _free_date(rid, base_year=2031):
    for _ in range(200):
        d = f"{base_year}-{uuid.uuid4().int % 12 + 1:02d}-{uuid.uuid4().int % 28 + 1:02d}"
        if not mdb.retailer_indents.find_one({"retailer_id": rid, "indent_date": d}) and \
           not mdb.deleted_indents.find_one({"retailer_id": rid, "indent_date": d}):
            return d
    raise RuntimeError("no free date")


def _create(h, rid, date, items):
    r = requests.post(f"{BASE_URL}/api/retailer-indents", headers=h,
                      json={"retailer_id": rid, "indent_date": date, "items": items, "remarks": TEST_REMARK})
    assert r.status_code in (200, 201), r.text
    iid = r.json().get("id") or r.json().get("indent_id")
    assert iid
    return iid


@pytest.fixture(scope="module", autouse=True)
def cleanup():
    yield
    mdb.retailer_indents.delete_many({"remarks": TEST_REMARK})
    mdb.deleted_indents.delete_many({"remarks": TEST_REMARK})


# --- Soft delete
def test_soft_delete(admin_h, retailer_id, good_item):
    d = _free_date(retailer_id)
    iid = _create(admin_h, retailer_id, d, [good_item])
    r = requests.delete(f"{BASE_URL}/api/retailer-indents/{iid}", headers=admin_h)
    assert r.status_code == 200 and r.json().get("soft_deleted") is True
    lst = requests.get(f"{BASE_URL}/api/retailer-indents", headers=admin_h,
                       params={"start_date": d, "end_date": d, "retailer_id": retailer_id}).json()
    lst = lst.get("items", lst) if isinstance(lst, dict) else lst
    assert iid not in [x["id"] for x in lst]
    snap = mdb.deleted_indents.find_one({"id": iid})
    assert snap and snap.get("deleted_at") and snap.get("deleted_by", {}).get("role") == "admin"
    assert snap["items"][0]["product_id"] == good_item["product_id"]


# --- Recently deleted list: cap 3, newest first
def test_deleted_recent_cap_and_order(admin_h, retailer_id, good_item):
    ids = []
    for _ in range(4):
        iid = _create(admin_h, retailer_id, _free_date(retailer_id), [good_item])
        assert requests.delete(f"{BASE_URL}/api/retailer-indents/{iid}", headers=admin_h).status_code == 200
        ids.append(iid)
        time.sleep(0.05)
    r = requests.get(f"{BASE_URL}/api/retailer-indents/deleted-recent", headers=admin_h)
    assert r.status_code == 200
    items = r.json()["items"]
    assert len(items) == 3
    assert [i["id"] for i in items] == list(reversed(ids[1:]))
    for i in items:
        assert i["retailer_id"] == retailer_id and i["indent_date"] and i["items"]
        assert i["deleted_at"] and i["deleted_by"]
        assert "_id" not in i
    print("deleted_at serialized as:", items[0]["deleted_at"])


def test_deleted_recent_staff_allowed(staff_h):
    r = requests.get(f"{BASE_URL}/api/retailer-indents/deleted-recent", headers=staff_h)
    assert r.status_code == 200 and "items" in r.json()


# --- Auth gates
@pytest.mark.parametrize("who", ["retailer_h", "ft_h"])
def test_deleted_recent_forbidden(who, request):
    h = request.getfixturevalue(who)
    assert requests.get(f"{BASE_URL}/api/retailer-indents/deleted-recent", headers=h).status_code == 403


@pytest.mark.parametrize("who", ["retailer_h", "ft_h"])
def test_restore_forbidden(who, request):
    h = request.getfixturevalue(who)
    assert requests.post(f"{BASE_URL}/api/retailer-indents/whatever-id/restore", headers=h).status_code == 403


def test_restore_not_found(admin_h):
    assert requests.post(f"{BASE_URL}/api/retailer-indents/nope-{uuid.uuid4()}/restore", headers=admin_h).status_code == 404


# --- Restore with ghost variant
def test_restore_with_ghost(admin_h, retailer_id, good_item):
    d = _free_date(retailer_id)
    ghost = {"product_id": good_item["product_id"], "product_name": "TEST_GhostProd",
             "variant_id": "ghost-xyz-999", "variant_name": "Ghost 999g", "quantity": 3}
    iid = _create(admin_h, retailer_id, d, [good_item, ghost])
    assert requests.delete(f"{BASE_URL}/api/retailer-indents/{iid}", headers=admin_h).status_code == 200
    r = requests.post(f"{BASE_URL}/api/retailer-indents/{iid}/restore", headers=admin_h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["message"] == "Indent restored"
    assert len(body["unresolved_items"]) == 1
    u = body["unresolved_items"][0]
    assert u["product_name"] == "TEST_GhostProd" and u["variant_name"] == "Ghost 999g" and u["quantity"] == 3
    lst = requests.get(f"{BASE_URL}/api/retailer-indents", headers=admin_h,
                       params={"start_date": d, "end_date": d, "retailer_id": retailer_id}).json()
    lst = lst.get("items", lst) if isinstance(lst, dict) else lst
    restored = [x for x in lst if x["id"] == iid]
    assert restored
    flags = {it["variant_id"]: it.get("unresolved_variant") for it in restored[0]["items"]}
    assert flags["ghost-xyz-999"] is True and flags[good_item["variant_id"]] is False
    assert mdb.deleted_indents.find_one({"id": iid}) is None


# --- Duplicate guard
def test_restore_duplicate_guard(admin_h, retailer_id, good_item):
    d = _free_date(retailer_id)
    a = _create(admin_h, retailer_id, d, [good_item])
    assert requests.delete(f"{BASE_URL}/api/retailer-indents/{a}", headers=admin_h).status_code == 200
    b = _create(admin_h, retailer_id, d, [good_item])
    assert b != a
    r = requests.post(f"{BASE_URL}/api/retailer-indents/{a}/restore", headers=admin_h)
    assert r.status_code == 409
    det = r.json()["detail"]
    assert det["existing_indent_id"] == b and det["retailer_id"] == retailer_id and det["indent_date"] == d
    assert det["message"]
    assert mdb.deleted_indents.find_one({"id": a}) is not None
    assert mdb.retailer_indents.count_documents({"retailer_id": retailer_id, "indent_date": d}) == 1


# --- Scope: other collections untouched
def test_soft_delete_scope(admin_h, retailer_id, good_item):
    cols = ["retailer_catalogue", "qc_packaging", "qc_invoices", "retailer_dispatches", "retailer_invoices"]
    iid = _create(admin_h, retailer_id, _free_date(retailer_id), [good_item])
    before = {c: mdb[c].count_documents({}) for c in cols}
    assert requests.delete(f"{BASE_URL}/api/retailer-indents/{iid}", headers=admin_h).status_code == 200
    after = {c: mdb[c].count_documents({}) for c in cols}
    assert before == after


# --- Retailer-initiated delete is a soft delete too
def test_retailer_delete_soft(retailer_h, good_item):
    d = _free_date("x")
    r = requests.post(f"{BASE_URL}/api/retailer-indents", headers=retailer_h,
                      json={"indent_date": d, "items": [good_item], "remarks": TEST_REMARK})
    if r.status_code not in (200, 201):
        pytest.skip(f"retailer create failed {r.status_code}")
    iid = r.json().get("id")
    r = requests.delete(f"{BASE_URL}/api/retailer-indents/{iid}", headers=retailer_h)
    assert r.status_code == 200 and r.json().get("soft_deleted") is True
    snap = mdb.deleted_indents.find_one({"id": iid})
    assert snap and snap["deleted_by"]["role"] == "retailer"
