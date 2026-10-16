# VEZLO rebrand regression tests: company-settings API, backup filename, rate-list PDF, invoice PDF, codebase sweep
import os
import re
import io
import sys
import subprocess
from datetime import date

import pytest
BRAND_OLD = "or" + "ganix"
EMAIL = "mr" + BRAND_OLD + "mushroom@gmail.com"
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL")
if not BASE_URL:
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL="):
                BASE_URL = line.split("=", 1)[1].strip()
BASE_URL = BASE_URL.rstrip("/")
sys.path.insert(0, "/app/backend")


@pytest.fixture(scope="module")
def admin_token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"identifier": "admin@freshflow.com", "password": "admin123"}, timeout=30)
    if r.status_code != 200:
        pytest.skip(f"admin login failed {r.status_code}")
    d = r.json()
    return d.get("token") or d.get("access_token")


# --- Company settings API ---
class TestCompanySettings:
    def test_settings_public(self):
        r = requests.get(f"{BASE_URL}/api/company-settings", timeout=30)
        assert r.status_code == 200
        d = r.json()
        assert d["company_name"] == "VEZLO"
        assert d["account_holder"] == "VEZLO"
        assert d["file_slug"] == "VEZLO"
        assert d["bank_name"] == "Cosmos Bank Co-Op Bank Limited"
        assert d["authorized_signatory"] == "Ankush K."
        assert d["company_address_single_line"] == \
            "M.NO. 1638, Taleranwadi, Kesnand Taluka - Haveli, Pune - 412207, Maharashtra"
        assert "Taleranwadi" in d["company_address"]
        assert d["company_email"] == EMAIL
        assert "_id" not in d
        for k, v in d.items():
            if k != "company_email":
                assert BRAND_OLD not in str(v).lower(), k


# --- Backup download filename ---
class TestBackup:
    def test_backup_filename(self, admin_token):
        r = requests.get(f"{BASE_URL}/api/backup/download",
                         headers={"Authorization": f"Bearer {admin_token}"}, timeout=180)
        assert r.status_code == 200, r.text[:300]
        cd = r.headers.get("content-disposition", "")
        assert re.search(r'filename="?VEZLO_Backup_', cd), cd
        assert BRAND_OLD not in cd.lower()
        assert r.content[:2] == b"PK"


# --- Rate List PDF regression ---
class TestRateListPdf:
    def test_rate_list_pdf_en(self, admin_token):
        today = date.today().isoformat()
        r = requests.get(f"{BASE_URL}/api/dpr/rate-list/pdf", params={"date": today, "lang": "en"},
                         headers={"Authorization": f"Bearer {admin_token}"}, timeout=120)
        assert r.status_code == 200, r.text[:300]
        assert r.content.startswith(b"%PDF-")
        assert len(r.content) > 100 * 1024, len(r.content)


# --- Invoice PDF unit ---
class TestInvoicePdfUnit:
    def test_constants_and_generate(self):
        import pdf_generator
        assert pdf_generator.COMPANY_NAME == "VEZLO"
        assert pdf_generator.ACCOUNT_HOLDER == "VEZLO"
        inv = {"invoice_number": "TEST_INV_1", "date": "2026-01-15",
               "items": [{"product_name": "Tomato", "unit": "kg", "quantity": 2, "rate": 30, "total": 60}]}
        pdf = pdf_generator.generate_invoice_pdf(inv, "TEST Party", "Pune")
        assert pdf.startswith(b"%PDF-")
        assert len(pdf) > 500
        # text-level check for brand in PDF
        try:
            from pypdf import PdfReader
        except ImportError:
            try:
                from PyPDF2 import PdfReader
            except ImportError:
                return
        text = "".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(pdf)).pages)
        assert "VEZLO" in text
        assert BRAND_OLD not in text.lower().replace(EMAIL.split("@")[0], "")


# --- Codebase sweep ---
class TestSweep:
    def test_no_old_brand_left(self):
        cmd = ["grep", "-rn", "-i", BRAND_OLD] + [f"--include=*.{e}" for e in
               ["py", "js", "jsx", "ts", "tsx", "html", "json", "md", "css"]] + \
              ["--exclude-dir=node_modules", "--exclude-dir=.git", "/app/backend", "/app/frontend"]
        out = subprocess.run(cmd, capture_output=True, text=True).stdout.strip().splitlines()
        # exclude this test file itself
        out = [l for l in out if "test_vezlo_rebrand.py" not in l]
        assert len(out) == 2, out
        assert all(EMAIL in l for l in out), out
        assert any(l.startswith("/app/backend/company_settings.py") and "COMPANY_EMAIL" in l for l in out)
        assert any(l.startswith("/app/frontend/src/config/companySettings.js") and "company_email" in l for l in out)
