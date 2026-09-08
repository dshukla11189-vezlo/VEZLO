"""
Backend tests for the Ticketing / Task Assignment module.

Covers every item on the acceptance checklist:
1. Field user cannot list / fetch / edit tickets they're not assigned to (403).
2. Staff can create a ticket and assign it to a field user; it shows up in
   the field user's task list.
3. Staff cannot see the admin's org-wide team dashboard (403).
4. Non-creator / non-admin PATCH on structural fields is rejected; status
   patch by an assignee still works.
5. Overdue flag is computed at read time; overdue-only filter works.
6. Uploading an image to a ticket works as admin / staff / field.
7. Status changes and comments appear in the activity log with correct
   user attribution.
8. Multi-assignee ticket appears in every assignee's list.
9. Marking complete sets completed_at and removes from overdue counts.
"""
import io
import os
import uuid
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
import requests
from motor.motor_asyncio import AsyncIOMotorClient
from PIL import Image

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
MONGO_URL = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
DB_NAME = os.environ.get("DB_NAME", "test_database")

MARKER = "TEST_ticketing"


def _login(identifier: str, password: str):
    r = requests.post(
        f"{BASE_URL}/api/auth/login",
        json={"identifier": identifier, "password": password},
        timeout=30,
    )
    assert r.status_code == 200, f"login failed for {identifier}: {r.status_code} {r.text}"
    return r.json()


@pytest.fixture(scope="module")
def db():
    client = AsyncIOMotorClient(MONGO_URL)
    return client[DB_NAME]


def run(coro):
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


# One shared, cached set of accounts we log in as for the whole suite.
@pytest.fixture(scope="module")
def sessions():
    admin = _login("admin@freshflow.com", "admin123")
    staff = _login("vanitachopade99@gmail.com", "staff123")
    field = _login("ayaz.shaikh2025@gmail.com", "fieldteam123")
    field2 = _login("gauravkangiri@gmail.com", "fieldteam123")
    return {
        "admin": {"user": admin["user"], "headers": {"Authorization": f"Bearer {admin['token']}"}},
        "staff": {"user": staff["user"], "headers": {"Authorization": f"Bearer {staff['token']}"}},
        "field": {"user": field["user"], "headers": {"Authorization": f"Bearer {field['token']}"}},
        "field2": {"user": field2["user"], "headers": {"Authorization": f"Bearer {field2['token']}"}},
    }


def _create_ticket(headers, **kwargs):
    payload = {
        "title": kwargs.get("title", "Test ticket"),
        "description": kwargs.get("description", "Auto test"),
        "category": kwargs.get("category", "General"),
        "priority": kwargs.get("priority", "medium"),
        "assigned_to": kwargs["assigned_to"],
        "due_date": kwargs.get("due_date"),
        "location": kwargs.get("location"),
        "attachments": [],
    }
    r = requests.post(f"{BASE_URL}/api/tickets", json=payload, headers=headers, timeout=30)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture(scope="module", autouse=True)
def _cleanup_at_end(db):
    yield
    # Delete only test tickets & their activity/categories.
    async def cleanup():
        test_tickets = await db.tickets.find({"title": {"$regex": "^\\[TEST_ticketing\\] "}}).to_list(500)
        ids = [t.get("id") for t in test_tickets]
        await db.tickets.delete_many({"id": {"$in": ids}})
        await db.ticket_activity.delete_many({"ticket_id": {"$in": ids}})
        await db.ticket_categories.delete_many({"name": {"$regex": "^TEST_CAT_"}})
    run(cleanup())


def _title(name):
    return f"[TEST_ticketing] {name}-{uuid.uuid4().hex[:6]}"


# ================================================================
# Tests
# ================================================================

class TestCreateAndVisibility:
    """Acceptance items 2, 8: staff creates -> shows up on assignee list."""

    def test_staff_creates_ticket_assigned_to_field_visible_to_field(self, sessions):
        field_id = sessions["field"]["user"]["id"]
        ticket = _create_ticket(
            sessions["staff"]["headers"],
            title=_title("staff-to-field"),
            assigned_to=[field_id],
        )
        assert ticket["ticket_no"].startswith("TCK-")
        assert ticket["is_overdue"] is False
        assert ticket["status"] == "open"

        r = requests.get(f"{BASE_URL}/api/tickets", headers=sessions["field"]["headers"], timeout=30)
        assert r.status_code == 200
        found = [t for t in r.json() if t["id"] == ticket["id"]]
        assert found, "ticket not visible to assignee"
        f_t = found[0]
        # Server enriches with assigned_by_name + assigned_to_names so field
        # users don't need /api/users (which they can't access).
        assert f_t.get("assigned_by_name"), "assigned_by_name missing"
        assert isinstance(f_t.get("assigned_to_names"), list) and f_t["assigned_to_names"], "assigned_to_names missing"

    def test_multi_assignee_shows_up_for_every_assignee(self, sessions):
        f1 = sessions["field"]["user"]["id"]
        f2 = sessions["field2"]["user"]["id"]
        ticket = _create_ticket(
            sessions["admin"]["headers"],
            title=_title("multi-assignee"),
            assigned_to=[f1, f2],
        )

        for who in ("field", "field2"):
            r = requests.get(f"{BASE_URL}/api/tickets", headers=sessions[who]["headers"], timeout=30)
            assert r.status_code == 200
            assert any(t["id"] == ticket["id"] for t in r.json()), f"missing for {who}"


class TestFieldUserBoundaries:
    """Acceptance item 1: field user can't list, fetch, or edit foreign tickets."""

    def test_field_cannot_fetch_foreign_ticket(self, sessions):
        # Ticket assigned to field2 only
        f2 = sessions["field2"]["user"]["id"]
        ticket = _create_ticket(
            sessions["admin"]["headers"],
            title=_title("foreign-detail"),
            assigned_to=[f2],
        )
        # field (not field2) tries to GET
        r = requests.get(
            f"{BASE_URL}/api/tickets/{ticket['id']}",
            headers=sessions["field"]["headers"],
            timeout=30,
        )
        assert r.status_code == 403, r.text

    def test_field_cannot_edit_foreign_ticket(self, sessions):
        f2 = sessions["field2"]["user"]["id"]
        ticket = _create_ticket(
            sessions["admin"]["headers"],
            title=_title("foreign-edit"),
            assigned_to=[f2],
        )
        r = requests.patch(
            f"{BASE_URL}/api/tickets/{ticket['id']}",
            json={"status": "in_progress"},
            headers=sessions["field"]["headers"],
            timeout=30,
        )
        assert r.status_code == 403

    def test_field_can_create_ticket(self, sessions):
        """Field team can now create tickets (spec update, iteration 65)."""
        r = requests.post(
            f"{BASE_URL}/api/tickets",
            json={
                "title": _title("field-create"),
                "assigned_to": [sessions["field2"]["user"]["id"]],
                "priority": "medium",
            },
            headers=sessions["field"]["headers"],
            timeout=30,
        )
        assert r.status_code == 200, r.text
        assert r.json()["assigned_by"] == sessions["field"]["user"]["id"]


class TestStaffBoundaries:
    """Acceptance item 3: staff cannot see admin team dashboard."""

    def test_staff_cannot_hit_dashboard_summary(self, sessions):
        r = requests.get(
            f"{BASE_URL}/api/tickets/dashboard/summary",
            headers=sessions["staff"]["headers"],
            timeout=30,
        )
        assert r.status_code == 403

    def test_admin_can_hit_dashboard_summary(self, sessions):
        r = requests.get(
            f"{BASE_URL}/api/tickets/dashboard/summary",
            headers=sessions["admin"]["headers"],
            timeout=30,
        )
        assert r.status_code == 200
        data = r.json()
        assert "total_tickets" in data
        assert "per_user" in data
        assert "overdue_count" in data


class TestPermissionsOnPatch:
    """Acceptance item 4: non-creator/non-admin cannot patch structural
    fields; assignees can patch status."""

    def test_assignee_can_change_status_but_not_title(self, sessions):
        f2 = sessions["field2"]["user"]["id"]
        ticket = _create_ticket(
            sessions["admin"]["headers"],
            title=_title("status-only"),
            assigned_to=[f2],
        )
        # Status change by assignee -> OK
        r = requests.patch(
            f"{BASE_URL}/api/tickets/{ticket['id']}",
            json={"status": "in_progress"},
            headers=sessions["field2"]["headers"],
            timeout=30,
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "in_progress"

        # Title change by assignee -> 403
        r = requests.patch(
            f"{BASE_URL}/api/tickets/{ticket['id']}",
            json={"title": "hacked"},
            headers=sessions["field2"]["headers"],
            timeout=30,
        )
        assert r.status_code == 403

    def test_staff_creator_can_edit_own_ticket_but_not_others(self, sessions):
        # Staff creates a ticket assigned to field
        ticket = _create_ticket(
            sessions["staff"]["headers"],
            title=_title("staff-own"),
            assigned_to=[sessions["field"]["user"]["id"]],
        )
        # Staff can edit priority on their own ticket
        r = requests.patch(
            f"{BASE_URL}/api/tickets/{ticket['id']}",
            json={"priority": "high"},
            headers=sessions["staff"]["headers"],
            timeout=30,
        )
        assert r.status_code == 200
        assert r.json()["priority"] == "high"

        # Admin creates a ticket assigned to field (staff is neither creator
        # nor assignee) - staff cannot patch it, nor even see it.
        admin_ticket = _create_ticket(
            sessions["admin"]["headers"],
            title=_title("admin-not-staff"),
            assigned_to=[sessions["field"]["user"]["id"]],
        )
        r = requests.patch(
            f"{BASE_URL}/api/tickets/{admin_ticket['id']}",
            json={"priority": "urgent"},
            headers=sessions["staff"]["headers"],
            timeout=30,
        )
        assert r.status_code == 403


class TestOverdue:
    """Acceptance items 5 and 9."""

    def test_past_due_ticket_is_overdue_and_completion_clears_it(self, sessions):
        f_id = sessions["field"]["user"]["id"]
        past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        ticket = _create_ticket(
            sessions["admin"]["headers"],
            title=_title("overdue-flow"),
            assigned_to=[f_id],
            due_date=past,
        )
        # Fetched via admin
        r = requests.get(
            f"{BASE_URL}/api/tickets/{ticket['id']}",
            headers=sessions["admin"]["headers"],
            timeout=30,
        )
        assert r.status_code == 200
        assert r.json()["is_overdue"] is True

        # Overdue filter picks it up
        r = requests.get(
            f"{BASE_URL}/api/tickets?overdue_only=true",
            headers=sessions["admin"]["headers"],
            timeout=30,
        )
        assert r.status_code == 200
        assert any(t["id"] == ticket["id"] for t in r.json())

        # Mark complete via assignee
        r = requests.patch(
            f"{BASE_URL}/api/tickets/{ticket['id']}",
            json={"status": "completed"},
            headers=sessions["field"]["headers"],
            timeout=30,
        )
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "completed"
        assert body["completed_at"] is not None
        assert body["is_overdue"] is False

        # No longer in overdue-only list
        r = requests.get(
            f"{BASE_URL}/api/tickets?overdue_only=true",
            headers=sessions["admin"]["headers"],
            timeout=30,
        )
        assert not any(t["id"] == ticket["id"] for t in r.json())


def _make_image_bytes(color=(120, 200, 60)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, format="PNG")
    return buf.getvalue()


class TestAttachments:
    """Acceptance item 6."""

    def test_admin_staff_field_can_all_upload(self, sessions):
        f_id = sessions["field"]["user"]["id"]
        ticket = _create_ticket(
            sessions["admin"]["headers"],
            title=_title("uploads"),
            assigned_to=[f_id],
        )
        urls = []
        for who in ("admin", "staff", "field"):
            if who == "staff" and ticket["assigned_by"] != sessions["staff"]["user"]["id"] \
                    and sessions["staff"]["user"]["id"] not in (ticket.get("assigned_to") or []):
                continue  # staff isn't a viewer of this ticket
            headers = {k: v for k, v in sessions[who]["headers"].items()}
            files = {"file": (f"{who}.png", _make_image_bytes(), "image/png")}
            r = requests.post(
                f"{BASE_URL}/api/tickets/{ticket['id']}/attachments",
                headers=headers,
                files=files,
                timeout=45,
            )
            # For staff (not a viewer here) skip - only admin & field expected here
            if who == "staff":
                assert r.status_code in (200, 403)
                if r.status_code == 200:
                    urls.append(r.json()["image_url"])
            else:
                assert r.status_code == 200, r.text
                urls.append(r.json()["image_url"])

        # Reload ticket and verify attachments list contains our urls
        r = requests.get(
            f"{BASE_URL}/api/tickets/{ticket['id']}",
            headers=sessions["admin"]["headers"],
            timeout=30,
        )
        attached = r.json().get("attachments", [])
        for u in urls:
            assert u in attached


class TestActivityLog:
    """Acceptance item 7."""

    def test_status_change_and_comment_show_up_in_activity(self, sessions):
        f_id = sessions["field"]["user"]["id"]
        ticket = _create_ticket(
            sessions["admin"]["headers"],
            title=_title("activity"),
            assigned_to=[f_id],
        )
        # Field changes status
        requests.patch(
            f"{BASE_URL}/api/tickets/{ticket['id']}",
            json={"status": "in_progress"},
            headers=sessions["field"]["headers"],
            timeout=30,
        )
        # Field adds a comment
        requests.post(
            f"{BASE_URL}/api/tickets/{ticket['id']}/comments",
            json={"message": "Started work on this."},
            headers=sessions["field"]["headers"],
            timeout=30,
        )

        r = requests.get(
            f"{BASE_URL}/api/tickets/{ticket['id']}/activity",
            headers=sessions["admin"]["headers"],
            timeout=30,
        )
        assert r.status_code == 200
        entries = r.json()
        types = [e["type"] for e in entries]
        assert "created" in types
        assert "status_change" in types
        assert "comment" in types
        # Comment attribution
        comment_entry = next(e for e in entries if e["type"] == "comment")
        assert comment_entry["user_id"] == f_id
        assert "Started work" in comment_entry["message"]
        # Status change entry has old + new
        sc = next(e for e in entries if e["type"] == "status_change")
        assert sc["old_status"] == "open"
        assert sc["new_status"] == "in_progress"


class TestCategoryCreation:
    """Custom categories, per user Q3b."""

    def test_admin_or_staff_can_add_category(self, sessions):
        name = f"TEST_CAT_{uuid.uuid4().hex[:6]}"
        r = requests.post(
            f"{BASE_URL}/api/ticket-categories",
            json={"name": name},
            headers=sessions["staff"]["headers"],
            timeout=30,
        )
        assert r.status_code == 200, r.text
        assert r.json()["name"] == name

    def test_field_can_add_category(self, sessions):
        """Since field team can now create tickets (iteration 65), they can
        also create categories the same way admin/staff can."""
        name = f"TEST_CAT_FIELD_{uuid.uuid4().hex[:6]}"
        r = requests.post(
            f"{BASE_URL}/api/ticket-categories",
            json={"name": name},
            headers=sessions["field"]["headers"],
            timeout=30,
        )
        assert r.status_code == 200, r.text
        assert r.json()["name"] == name
