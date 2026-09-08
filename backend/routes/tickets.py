"""
Ticketing / Task Assignment Module
==================================
Admin/Staff create and assign tickets to Admin/Staff/Field team members.
Field team receives tickets, updates status, and attaches proof photos.
Pendency (overdue) is COMPUTED at read time - never stored.

Ports the logic from the standalone Vezlo Ticketing prototype but wires
into the ERP's existing users, JWT auth, and Emergent Object Storage.
"""
import io
import uuid
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from PIL import Image

from dependencies import db, get_current_user, logger
from models import (
    TicketCategoryCreate,
    TicketCommentCreate,
    TicketCreate,
    TicketUpdate,
)
from object_storage import get_object, get_storage_path, put_object

router = APIRouter(tags=["tickets"])


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _to_aware(dt):
    if dt is None:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except Exception:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _strip_mongo(doc: dict) -> dict:
    """Drop _id and normalise datetimes for JSON serialisation."""
    if not doc:
        return doc
    out = dict(doc)
    out.pop("_id", None)
    for k, v in list(out.items()):
        if isinstance(v, datetime):
            out[k] = v.isoformat()
    return out


async def _enrich_tickets_with_names(tickets: list) -> list:
    """Batch-resolve user ids -> names on a list of already-annotated
    tickets, so the frontend doesn't need `/api/users` (which is admin/staff
    only and 403s field_team users) to render assignee/creator names."""
    if not tickets:
        return tickets
    user_ids: set = set()
    for t in tickets:
        if t.get("assigned_by"):
            user_ids.add(t["assigned_by"])
        for uid in t.get("assigned_to") or []:
            user_ids.add(uid)
    names: dict = {}
    if user_ids:
        async for u in db.users.find(
            {"id": {"$in": list(user_ids)}},
            {"_id": 0, "id": 1, "name": 1, "email": 1, "role": 1},
        ):
            names[u["id"]] = {"name": u.get("name") or u.get("email") or "Unknown", "role": u.get("role", "")}
    for t in tickets:
        t["assigned_by_name"] = names.get(t.get("assigned_by"), {}).get("name")
        t["assigned_to_names"] = [
            names.get(uid, {}).get("name") or uid for uid in (t.get("assigned_to") or [])
        ]
    return tickets


async def _enrich_single_ticket(t: dict) -> dict:
    return (await _enrich_tickets_with_names([t]))[0]


def annotate_ticket(t: dict) -> dict:
    """Serialise a ticket doc and derive is_overdue at read time."""
    t = _strip_mongo(t)
    due = _to_aware(t.get("due_date"))
    status = t.get("status") or "open"
    t["is_overdue"] = bool(
        due and status not in ("completed", "cancelled") and due < now_utc()
    )
    return t


async def _next_ticket_number() -> int:
    doc = await db.ticket_counters.find_one_and_update(
        {"_id": "ticket_number"},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=True,
    )
    return doc["seq"]


async def _validate_assignees(user_ids: List[str]) -> None:
    """Every id in user_ids must belong to a real admin/staff/field_team user."""
    if not user_ids:
        return
    users = await db.users.find(
        {"id": {"$in": user_ids}, "role": {"$in": ["admin", "staff", "field_team"]}},
        {"_id": 0, "id": 1},
    ).to_list(len(user_ids))
    found = {u["id"] for u in users}
    missing = [uid for uid in user_ids if uid not in found]
    if missing:
        raise HTTPException(400, f"assigned_to user(s) not found or not assignable: {missing}")


async def _log_activity(
    ticket_id: str,
    user_id: str,
    kind: str,
    message: str,
    *,
    old_status: Optional[str] = None,
    new_status: Optional[str] = None,
    attachment_url: Optional[str] = None,
) -> None:
    entry = {
        "id": str(uuid.uuid4()),
        "ticket_id": ticket_id,
        "user_id": user_id,
        "type": kind,
        "message": message,
        "created_at": now_utc(),
    }
    if old_status is not None:
        entry["old_status"] = old_status
    if new_status is not None:
        entry["new_status"] = new_status
    if attachment_url is not None:
        entry["attachment_url"] = attachment_url
    await db.ticket_activity.insert_one(entry)


def _can_create(user: dict) -> bool:
    # admin, staff, and field team can all create tickets.
    return user.get("role") in ("admin", "staff", "field_team")


def _is_admin(user: dict) -> bool:
    return user.get("role") == "admin"


def _viewer_permissions(t: dict, user: dict) -> dict:
    """Return {can_view, can_edit_structural, can_change_status}."""
    uid = user.get("user_id")
    role = user.get("role")
    is_admin = role == "admin"
    is_creator = t.get("assigned_by") == uid
    is_assignee = uid in (t.get("assigned_to") or [])
    can_view = is_admin or is_creator or is_assignee
    # "structural" = title, description, category, priority, assigned_to,
    # due_date, location. Only admin (any ticket) and the ticket's own
    # creator (staff OR field_team, on their own tickets) can change these.
    # Assignees who are not the creator cannot.
    can_edit_structural = is_admin or (role in ("staff", "field_team") and is_creator)
    can_change_status = is_admin or is_creator or is_assignee
    return {
        "can_view": can_view,
        "can_edit_structural": can_edit_structural,
        "can_change_status": can_change_status,
        "is_admin": is_admin,
        "is_creator": is_creator,
        "is_assignee": is_assignee,
    }


def _compress_image(raw: bytes, max_size: int = 1200) -> bytes:
    """Resize + convert to WebP (same pattern as products_packaging)."""
    img = Image.open(io.BytesIO(raw))
    if img.mode in ("RGBA", "LA", "P"):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode == "P":
            img = img.convert("RGBA")
        bg.paste(img, mask=img.split()[-1] if img.mode == "RGBA" else None)
        img = bg
    elif img.mode != "RGB":
        img = img.convert("RGB")
    if img.width > max_size or img.height > max_size:
        img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="WEBP", quality=85, method=6)
    return out.getvalue()


# --------------------------------------------------------------------------
# Ticket Categories (small config collection)
# --------------------------------------------------------------------------

DEFAULT_CATEGORIES = [
    "Field Visit",
    "Data Quality",
    "Reporting",
    "Onboarding",
    "Marketing",
    "General",
]


@router.get("/ticket-categories")
async def list_ticket_categories(current_user: dict = Depends(get_current_user)):
    """Anyone logged in can list categories (used by the New Ticket form)."""
    docs = await db.ticket_categories.find({}, {"_id": 0}).sort("name", 1).to_list(200)
    if not docs:
        # First-time bootstrap: seed defaults on first read.
        now = now_utc()
        seeds = [
            {"id": str(uuid.uuid4()), "name": n, "created_at": now, "created_by": "system"}
            for n in DEFAULT_CATEGORIES
        ]
        await db.ticket_categories.insert_many(seeds)
        docs = [_strip_mongo(s) for s in seeds]
    else:
        docs = [_strip_mongo(d) for d in docs]
    return docs


@router.post("/ticket-categories")
async def create_ticket_category(
    payload: TicketCategoryCreate,
    current_user: dict = Depends(get_current_user),
):
    """Admin or staff can add a new ticket category."""
    if not _can_create(current_user):
        raise HTTPException(403, "Only admin/staff can create categories")
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(400, "Category name is required")
    existing = await db.ticket_categories.find_one(
        {"name": {"$regex": f"^{name}$", "$options": "i"}}, {"_id": 0}
    )
    if existing:
        return _strip_mongo(existing)
    doc = {
        "id": str(uuid.uuid4()),
        "name": name,
        "created_at": now_utc(),
        "created_by": current_user.get("user_id"),
    }
    await db.ticket_categories.insert_one(doc)
    return _strip_mongo(doc)


# --------------------------------------------------------------------------
# Tickets
# --------------------------------------------------------------------------

@router.get("/tickets/assignable-users")
async def list_assignable_users(current_user: dict = Depends(get_current_user)):
    """
    Return the list of users who can be assigned a ticket (admin / staff /
    field_team). Accessible by anyone who can create tickets so the New
    Ticket modal works without needing the admin-only /api/users endpoint.
    """
    if current_user.get("role") not in ("admin", "staff", "field_team"):
        raise HTTPException(403, "Not authorized")
    users = await db.users.find(
        {"role": {"$in": ["admin", "staff", "field_team"]}},
        {"_id": 0, "id": 1, "name": 1, "email": 1, "role": 1},
    ).to_list(500)
    return sorted(users, key=lambda u: (u.get("role") or "", u.get("name") or ""))


@router.get("/tickets/dashboard/summary")
async def tickets_dashboard_summary(current_user: dict = Depends(get_current_user)):
    """Admin-only org-wide workload dashboard."""
    if not _is_admin(current_user):
        raise HTTPException(403, "Admin only")

    all_tickets = [annotate_ticket(t) async for t in db.tickets.find({})]

    by_status: dict = {}
    for t in all_tickets:
        by_status[t.get("status", "open")] = by_status.get(t.get("status", "open"), 0) + 1

    overdue = [t for t in all_tickets if t.get("is_overdue")]

    # Only build per-user rows for admin/staff/field_team users
    users = await db.users.find(
        {"role": {"$in": ["admin", "staff", "field_team"]}},
        {"_id": 0, "id": 1, "name": 1, "role": 1, "email": 1},
    ).to_list(500)
    users_by_id = {u["id"]: u for u in users}

    per_user: dict = {}
    for t in all_tickets:
        for uid in t.get("assigned_to", []) or []:
            u = users_by_id.get(uid)
            bucket = per_user.setdefault(uid, {
                "user_id": uid,
                "name": (u or {}).get("name", "Unknown"),
                "role": (u or {}).get("role", ""),
                "email": (u or {}).get("email", ""),
                "open": 0, "in_progress": 0, "blocked": 0,
                "completed": 0, "cancelled": 0, "overdue": 0,
                "total": 0,
            })
            status = t.get("status", "open")
            if status in bucket:
                bucket[status] += 1
            bucket["total"] += 1
            if t.get("is_overdue"):
                bucket["overdue"] += 1

    return {
        "total_tickets": len(all_tickets),
        "by_status": by_status,
        "overdue_count": len(overdue),
        "per_user": sorted(per_user.values(), key=lambda r: r["total"], reverse=True),
    }


@router.get("/tickets")
async def list_tickets(
    status: Optional[str] = None,
    assigned_to: Optional[str] = None,
    assigned_by: Optional[str] = None,
    overdue_only: bool = False,
    q: Optional[str] = Query(default=None, description="Free-text search on title/ticket_no"),
    current_user: dict = Depends(get_current_user),
):
    """
    Role-scoped list:
      - admin: all tickets, may filter by assigned_to / assigned_by / status
      - staff: tickets they created OR are assigned to (union)
      - field_team: tickets assigned to them only
    """
    role = current_user.get("role")
    uid = current_user.get("user_id")
    query: dict = {}

    if role == "admin":
        if assigned_to:
            query["assigned_to"] = assigned_to
        if assigned_by:
            query["assigned_by"] = assigned_by
    elif role in ("staff", "field_team"):
        # Staff and field_team see everything they created OR are assigned to.
        query["$or"] = [{"assigned_by": uid}, {"assigned_to": uid}]
    else:
        # retailer or other roles have no access
        raise HTTPException(403, "Not authorized")

    if status:
        query["status"] = status
    if q:
        # $or with existing $or requires $and - handle both cases
        text_or = [
            {"title": {"$regex": q, "$options": "i"}},
            {"ticket_no": {"$regex": q, "$options": "i"}},
        ]
        if "$or" in query:
            existing_or = query.pop("$or")
            query["$and"] = [{"$or": existing_or}, {"$or": text_or}]
        else:
            query["$or"] = text_or

    tickets = [annotate_ticket(t) async for t in db.tickets.find(query).sort("created_at", -1)]
    if overdue_only:
        tickets = [t for t in tickets if t["is_overdue"]]
    await _enrich_tickets_with_names(tickets)
    return tickets


@router.post("/tickets")
async def create_ticket(
    payload: TicketCreate,
    current_user: dict = Depends(get_current_user),
):
    """Admin or Staff can create + assign a ticket."""
    if not _can_create(current_user):
        raise HTTPException(403, "Only admin or staff can create tickets")

    await _validate_assignees(payload.assigned_to)

    number = await _next_ticket_number()
    ticket_id = str(uuid.uuid4())
    now = now_utc()
    doc = {
        "id": ticket_id,
        "ticket_no": f"TCK-{number}",
        "title": payload.title,
        "description": payload.description or "",
        "category": payload.category or "General",
        "priority": payload.priority,
        "assigned_to": payload.assigned_to,
        "assigned_by": current_user.get("user_id"),
        "status": "open",
        "due_date": payload.due_date,
        "location": payload.location,
        "attachments": payload.attachments or [],
        "created_at": now,
        "updated_at": now,
        "completed_at": None,
    }
    await db.tickets.insert_one(doc)
    await _log_activity(
        ticket_id,
        current_user.get("user_id"),
        "created",
        f"Ticket created and assigned to {len(payload.assigned_to)} user(s).",
    )
    return await _enrich_single_ticket(annotate_ticket(doc))


@router.get("/tickets/{ticket_id}")
async def get_ticket(
    ticket_id: str,
    current_user: dict = Depends(get_current_user),
):
    t = await db.tickets.find_one({"id": ticket_id})
    if not t:
        raise HTTPException(404, "Ticket not found")
    perms = _viewer_permissions(t, current_user)
    if not perms["can_view"]:
        raise HTTPException(403, "Not your ticket")
    return await _enrich_single_ticket(annotate_ticket(t))


@router.patch("/tickets/{ticket_id}")
async def update_ticket(
    ticket_id: str,
    payload: TicketUpdate,
    current_user: dict = Depends(get_current_user),
):
    t = await db.tickets.find_one({"id": ticket_id})
    if not t:
        raise HTTPException(404, "Ticket not found")

    perms = _viewer_permissions(t, current_user)
    if not perms["can_view"]:
        raise HTTPException(403, "Not your ticket")

    updates = payload.model_dump(exclude_unset=True, mode="python")
    if not updates:
        raise HTTPException(400, "No fields to update")

    structural_fields = {"title", "description", "category", "priority", "assigned_to", "due_date", "location"}
    is_structural_change = bool(set(updates.keys()) & structural_fields)

    if is_structural_change and not perms["can_edit_structural"]:
        raise HTTPException(
            403,
            "Only admin or the ticket creator (staff) can edit this ticket's structural fields",
        )

    if "status" in updates and not perms["can_change_status"]:
        raise HTTPException(403, "You cannot change the status of this ticket")

    if "assigned_to" in updates:
        await _validate_assignees(updates["assigned_to"])

    # Log status change BEFORE writing (so we have both old + new snapshot).
    if "status" in updates and updates["status"] != t.get("status"):
        await _log_activity(
            ticket_id,
            current_user.get("user_id"),
            "status_change",
            f"Status changed from {t.get('status')} to {updates['status']}",
            old_status=t.get("status"),
            new_status=updates["status"],
        )
        if updates["status"] == "completed":
            updates["completed_at"] = now_utc()
        elif t.get("status") == "completed" and updates["status"] != "completed":
            # Un-completing: clear the timestamp so overdue math is honest.
            updates["completed_at"] = None

    if "assigned_to" in updates and set(updates["assigned_to"]) != set(t.get("assigned_to") or []):
        await _log_activity(
            ticket_id,
            current_user.get("user_id"),
            "reassigned",
            f"Ticket reassigned ({len(updates['assigned_to'])} assignee(s)).",
        )

    updates["updated_at"] = now_utc()
    await db.tickets.update_one({"id": ticket_id}, {"$set": updates})
    t = await db.tickets.find_one({"id": ticket_id})
    return await _enrich_single_ticket(annotate_ticket(t))


@router.post("/tickets/{ticket_id}/comments")
async def add_comment(
    ticket_id: str,
    payload: TicketCommentCreate,
    current_user: dict = Depends(get_current_user),
):
    t = await db.tickets.find_one({"id": ticket_id})
    if not t:
        raise HTTPException(404, "Ticket not found")
    perms = _viewer_permissions(t, current_user)
    if not perms["can_view"]:
        raise HTTPException(403, "Not your ticket")
    msg = (payload.message or "").strip()
    if not msg and not payload.attachment_url:
        raise HTTPException(400, "Comment must have a message or an attachment")

    await _log_activity(
        ticket_id,
        current_user.get("user_id"),
        "comment",
        msg or "(photo attached)",
        attachment_url=payload.attachment_url,
    )
    return {"ok": True}


@router.get("/tickets/{ticket_id}/activity")
async def get_activity(
    ticket_id: str,
    current_user: dict = Depends(get_current_user),
):
    t = await db.tickets.find_one({"id": ticket_id})
    if not t:
        raise HTTPException(404, "Ticket not found")
    perms = _viewer_permissions(t, current_user)
    if not perms["can_view"]:
        raise HTTPException(403, "Not your ticket")

    items = [
        _strip_mongo(a)
        async for a in db.ticket_activity.find({"ticket_id": ticket_id}).sort("created_at", 1)
    ]
    # attach user names for display
    user_ids = {i["user_id"] for i in items if i.get("user_id")}
    users = {}
    if user_ids:
        async for u in db.users.find(
            {"id": {"$in": list(user_ids)}}, {"_id": 0, "id": 1, "name": 1, "role": 1}
        ):
            users[u["id"]] = u
    for i in items:
        uinfo = users.get(i.get("user_id"), {})
        i["user_name"] = uinfo.get("name", "Unknown")
        i["user_role"] = uinfo.get("role", "")
    return items


# --------------------------------------------------------------------------
# Attachments (Emergent Object Storage)
# --------------------------------------------------------------------------

@router.post("/tickets/{ticket_id}/attachments")
async def upload_ticket_attachment(
    ticket_id: str,
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    """Uploads an image to Emergent Object Storage and appends its URL onto
    the ticket's `attachments` list. Anyone who can view the ticket (admin,
    creator, or assignee) can attach a photo."""
    t = await db.tickets.find_one({"id": ticket_id})
    if not t:
        raise HTTPException(404, "Ticket not found")
    perms = _viewer_permissions(t, current_user)
    if not perms["can_view"]:
        raise HTTPException(403, "Not your ticket")

    if file.content_type not in {"image/jpeg", "image/jpg", "image/png", "image/webp"}:
        raise HTTPException(400, "Only JPEG, PNG, or WebP images are allowed")

    contents = await file.read()
    if len(contents) > 10 * 1024 * 1024:
        raise HTTPException(400, "Image must be under 10MB")

    try:
        webp = _compress_image(contents, max_size=1200)
        filename = f"{uuid.uuid4().hex}.webp"
        storage_path = get_storage_path("tickets", filename)
        put_object(storage_path, webp, "image/webp")
        image_url = f"/api/storage/tickets/{filename}"

        await db.tickets.update_one(
            {"id": ticket_id},
            {
                "$push": {"attachments": image_url},
                "$set": {"updated_at": now_utc()},
            },
        )
        await _log_activity(
            ticket_id,
            current_user.get("user_id"),
            "attachment",
            "Image attached to ticket",
            attachment_url=image_url,
        )
        return {"image_url": image_url}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Ticket attachment upload failed: {e}")
        raise HTTPException(500, "Failed to upload attachment")


@router.get("/storage/tickets/{filename}")
async def serve_ticket_image(filename: str):
    """Serve a ticket image from Emergent Object Storage."""
    try:
        storage_path = get_storage_path("tickets", filename)
        data, content_type = get_object(storage_path)
        return Response(content=data, media_type=content_type)
    except Exception as e:
        logger.error(f"Failed to serve ticket image {filename}: {e}")
        raise HTTPException(404, "Image not found")
