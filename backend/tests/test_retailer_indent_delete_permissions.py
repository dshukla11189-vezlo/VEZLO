"""
Regression tests for retailer-indent delete permissions:
  * Admin can delete any indent (retailer-generated included)
  * Staff / field_team CANNOT delete retailer-generated indents (403)
  * Retailers can only delete their own indents
"""

import os
import pytest
import requests

API_URL = os.environ.get(
    "TEST_API_URL",
    "https://produce-hub-122.preview.emergentagent.com",
)

ADMIN_LOGIN = {"identifier": "admin@freshflow.com", "password": "admin123"}
STAFF_LOGIN = {"identifier": "vanitachopade99@gmail.com", "password": "staff123"}
RETAILER_LOGIN = {"identifier": "tamannamart08@gmail.com", "password": "retailer123"}


def _login(payload):
    r = requests.post(f"{API_URL}/api/auth/login", json=payload, timeout=15)
    r.raise_for_status()
    return r.json()["token"]


def _create_retailer_indent(retailer_token, indent_date="2026-09-15"):
    body = {
        "indent_date": indent_date,
        "items": [
            {
                "product_id": "regression-test-p1",
                "product_name": "Regression Test",
                "variant_id": "",
                "variant_name": "",
                "quantity": 1,
                "status": "pending",
            }
        ],
    }
    r = requests.post(
        f"{API_URL}/api/retailer-indents",
        json=body,
        headers={"Authorization": f"Bearer {retailer_token}"},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()["id"]


@pytest.fixture(scope="module")
def tokens():
    return {
        "admin": _login(ADMIN_LOGIN),
        "staff": _login(STAFF_LOGIN),
        "retailer": _login(RETAILER_LOGIN),
    }


def test_staff_cannot_delete_retailer_generated_indent(tokens):
    indent_id = _create_retailer_indent(tokens["retailer"])
    try:
        r = requests.delete(
            f"{API_URL}/api/retailer-indents/{indent_id}",
            headers={"Authorization": f"Bearer {tokens['staff']}"},
            timeout=15,
        )
        assert r.status_code == 403, f"Expected 403, got {r.status_code}: {r.text}"
        assert "Only admin can delete" in r.text
    finally:
        requests.delete(
            f"{API_URL}/api/retailer-indents/{indent_id}",
            headers={"Authorization": f"Bearer {tokens['admin']}"},
            timeout=15,
        )


def test_admin_can_delete_retailer_generated_indent(tokens):
    indent_id = _create_retailer_indent(tokens["retailer"])
    r = requests.delete(
        f"{API_URL}/api/retailer-indents/{indent_id}",
        headers={"Authorization": f"Bearer {tokens['admin']}"},
        timeout=15,
    )
    assert r.status_code == 200, f"Expected 200, got {r.status_code}: {r.text}"


def test_retailer_can_delete_own_retailer_generated_indent(tokens):
    indent_id = _create_retailer_indent(tokens["retailer"])
    r = requests.delete(
        f"{API_URL}/api/retailer-indents/{indent_id}",
        headers={"Authorization": f"Bearer {tokens['retailer']}"},
        timeout=15,
    )
    assert r.status_code == 200, f"Expected 200, got {r.status_code}: {r.text}"
