"""
Shared dependencies for all route modules
This module provides database connections, authentication utilities, and shared constants.
"""
from fastapi import HTTPException, Depends, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from motor.motor_asyncio import AsyncIOMotorClient
from dotenv import load_dotenv
from pathlib import Path
import os
import jwt
import bcrypt
from datetime import datetime, timezone, timedelta
import logging
import random
import string
import uuid
import asyncio
import traceback

# Load environment
ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# Logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger("freshflow")

# MongoDB connection with optimized settings for production reliability
mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(
    mongo_url,
    timeoutMS=60000,
    maxPoolSize=30,
    minPoolSize=5,
    maxIdleTimeMS=30000,
    serverSelectionTimeoutMS=10000,
    connectTimeoutMS=10000,
    socketTimeoutMS=30000,
    waitQueueTimeoutMS=10000,
    retryWrites=True,
    retryReads=True,
    appName="Vezlo",
)
db = client[os.environ['DB_NAME']]

# Security
security = HTTPBearer()
SECRET_KEY = os.environ.get('JWT_SECRET_KEY', 'freshflow-secret-key-change-in-production')
ALGORITHM = "HS256"

# Hindi translations for all products
HINDI_PRODUCT_NAMES = {
    "Amaranthus Green": "हरा चौलाई",
    "Amaranthus Red": "लाल चौलाई",
    "Coriander": "धनिया",
    "Curry Leaves": "करी पत्ता",
    "Dill Leaf": "सोया पत्ता",
    "Fenugreek (Methi)": "मेथी",
    "Fresh Mint Leaves": "पुदीना",
    "Premium Fresh Mint Leaves": "प्रीमियम पुदीना",
    "Palak": "पालक",
    "Spinach": "पालक",
    "Tomato Hybrid": "हाइब्रिड टमाटर",
    "Lemon": "नींबू",
    "Raw Mango": "कच्चा आम",
    "Banana": "केला",
    "Banana ": "केला",
    "Onion": "प्याज",
    "Potato": "आलू",
    "Garlic": "लहसुन",
    "Ginger": "अदरक",
    "Carrot": "गाजर",
    "Radish": "मूली",
    "Peeled Garlic": "छिला लहसुन",
    "Bottle Gourd": "लौकी",
    "Bitter gourd": "करेला",
    "Cucumber": "खीरा",
    "Ridge Gourd": "तोरी",
    "Capsicum": "शिमला मिर्च",
    "Green capcicum ": "हरी शिमला मिर्च",
    "Chilli Light Green": "हल्की हरी मिर्च",
    "Chilli": "मिर्च",
    "Green chilli ": "हरी मिर्च",
    "Green chilli": "हरी मिर्च",
    "Cauliflower": "फूलगोभी",
    "Cabbage ": "पत्तागोभी",
    "Cabbage": "पत्तागोभी",
    "Button Mushroom": "बटन मशरूम",
    "Brinjal": "बैंगन",
    "Lady Finger": "भिंडी",
    "Cluster Beans": "ग्वार फली",
    "Spring onion ": "हरा प्याज",
    "Spring onion": "हरा प्याज",
    "Green Pea": "हरी मटर",
    "Soaked chole": "भीगे छोले",
    "Soaked yellow peas": "भीगी पीली मटर",
    "Soaked Green peas": "भीगी हरी मटर",
    "Sprouted matki": "अंकुरित मोठ",
    "Matki Sprouts": "मोठ स्प्राउट्स",
    "Soaked Harbhara": "भीगा हरभरा",
    "Sprouted moong": "अंकुरित मूंग",
    "Mixed Sprouts ": "मिक्स स्प्राउट्स",
    "Mixed Sprouts": "मिक्स स्प्राउट्स",
    "Brinjal Bharta": "बैंगन भर्ता",
    "French Beans": "फ्रेंच बीन्स",
    "Green Cucumber": "हरा खीरा",
    "Hyacinth Beans": "सेम",
    "Broccoli": "ब्रोकोली",
    "Iceberg Lettuce": "आइसबर्ग लेट्टुस",
    "Red Cabbage": "लाल पत्तागोभी",
    "Red Yellow Capsicum": "लाल पीली शिमला मिर्च",
    "Cherry Tomato": "चेरी टमाटर",
    "Baby Corn": "बेबी कॉर्न",
    "Sweet Corn": "स्वीट कॉर्न",
    "Shimla Apple": "शिमला सेब",
    "Green & Yellow Zucchini": "हरी और पीली जुकिनी",
    "Apple - Royal Gala": "सेब - रॉयल गाला",
    "Mango - Kesar": "आम - केसर",
    "Watermelon": "तरबूज",
    "Mini Orange": "मिनी संतरा",
    "Black Chickpea": "काला चना",
    "Muskmelon ": "खरबूजा",
    "Muskmelon": "खरबूजा",
    "Beetroot": "चुकंदर",
    "Pomegranate": "अनार",
    "Guava": "अमरूद",
    "Jamun Fruit": "जामुन",
    "Drumstick": "सहजन",
    "Elaichi Banana": "इलायची केला",
    "Mango - Hapus": "आम - हापुस",
    "Sweet Potato": "शकरकंद",
    "Ivy Gourd": "टिंडा",
    "Papaya": "पपीता",
    "Pointed Gourd": "परवल",
    "Striped Muskmelon": "धारीदार खरबूजा",
    "Sponge Gourd": "नेनुआ",
    "Raw Groundnut": "कच्ची मूंगफली",
}

# Marathi Product Names Dictionary
MARATHI_PRODUCT_NAMES = {
    "Amaranthus Green": "हिरवी माठ",
    "Amaranthus Red": "लाल माठ",
    "Coriander": "कोथिंबीर",
    "Curry Leaves": "कढीपत्ता",
    "Dill Leaf": "शेपू",
    "Fenugreek (Methi)": "मेथी",
    "Fresh Mint Leaves": "पुदिना",
    "Premium Fresh Mint Leaves": "प्रीमियम पुदिना",
    "Palak": "पालक",
    "Spinach": "पालक",
    "Tomato Hybrid": "हायब्रिड टोमॅटो",
    "Lemon": "लिंबू",
    "Raw Mango": "कैरी",
    "Banana": "केळी",
    "Banana ": "केळी",
    "Onion": "कांदा",
    "Potato": "बटाटा",
    "Garlic": "लसूण",
    "Ginger": "आले",
    "Carrot": "गाजर",
    "Radish": "मुळा",
    "Peeled Garlic": "सोललेला लसूण",
    "Bottle Gourd": "दुधी भोपळा",
    "Bitter gourd": "कारले",
    "Cucumber": "काकडी",
    "Ridge Gourd": "दोडका",
    "Capsicum": "ढोबळी मिरची",
    "Green capcicum ": "हिरवी ढोबळी मिरची",
    "Chilli Light Green": "हलकी हिरवी मिरची",
    "Chilli": "मिरची",
    "Green chilli ": "हिरवी मिरची",
    "Green chilli": "हिरवी मिरची",
    "Cauliflower": "फुलकोबी",
    "Cabbage ": "कोबी",
    "Cabbage": "कोबी",
    "Button Mushroom": "बटण मशरूम",
    "Brinjal": "वांगी",
    "Lady Finger": "भेंडी",
    "Cluster Beans": "गवार",
    "Spring onion ": "पात कांदा",
    "Spring onion": "पात कांदा",
    "Green Pea": "हिरवे वाटाणे",
    "Soaked chole": "भिजवलेले छोले",
    "Soaked yellow peas": "भिजवलेले पिवळे वाटाणे",
    "Soaked Green peas": "भिजवलेले हिरवे वाटाणे",
    "Sprouted matki": "मोड आलेले मटकी",
    "Matki Sprouts": "मटकी स्प्राउट्स",
    "Soaked Harbhara": "भिजवलेले हरभरा",
    "Sprouted moong": "मोड आलेले मूग",
    "Mixed Sprouts ": "मिश्र स्प्राउट्स",
    "Mixed Sprouts": "मिश्र स्प्राउट्स",
    "Brinjal Bharta": "वांग्याचे भरीत",
    "French Beans": "फ्रेंच बीन्स",
    "Green Cucumber": "हिरवी काकडी",
    "Hyacinth Beans": "पावटा",
    "Broccoli": "ब्रोकोली",
    "Iceberg Lettuce": "आइसबर्ग लेट्युस",
    "Red Cabbage": "लाल कोबी",
    "Red Yellow Capsicum": "लाल पिवळी ढोबळी मिरची",
    "Cherry Tomato": "चेरी टोमॅटो",
    "Baby Corn": "बेबी कॉर्न",
    "Sweet Corn": "स्वीट कॉर्न",
    "Shimla Apple": "शिमला सफरचंद",
    "Green & Yellow Zucchini": "हिरवी आणि पिवळी झुकिनी",
    "Apple - Royal Gala": "सफरचंद - रॉयल गाला",
    "Mango - Kesar": "आंबा - केशर",
    "Watermelon": "कलिंगड",
    "Mini Orange": "मिनी संत्री",
    "Black Chickpea": "काळा चणा",
    "Muskmelon ": "खरबूज",
    "Muskmelon": "खरबूज",
    "Beetroot": "बीटरूट",
    "Pomegranate": "डाळिंब",
    "Guava": "पेरू",
    "Jamun Fruit": "जांभूळ",
    "Drumstick": "शेवगा",
    "Elaichi Banana": "वेलची केळी",
    "Mango - Hapus": "आंबा - हापूस",
    "Sweet Potato": "रताळे",
    "Ivy Gourd": "तोंडली",
    "Papaya": "पपई",
    "Pointed Gourd": "परवळ",
    "Striped Muskmelon": "पट्टेदार खरबूज",
    "Sponge Gourd": "घोसाळी",
    "Raw Groundnut": "कच्चे शेंगदाणे",
}


# Auth Helper Functions
def hash_password(password: str) -> str:
    """Hash a password using bcrypt"""
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')


def verify_password(password: str, hashed: str) -> bool:
    """Verify a password against a hash"""
    return bcrypt.checkpw(password.encode('utf-8'), hashed.encode('utf-8'))


def create_token(user_id: str, email: str, role: str, token_version: int = 0) -> str:
    """Create a JWT token for a user.

    `token_version` is embedded as the `tv` claim. Every authenticated
    request compares it against the user's current `token_version` in the
    database; a mismatch forces the client to re-authenticate. This is how
    "auto-logout after password change" works without maintaining a
    server-side session store.
    """
    payload = {
        "user_id": user_id,
        "email": email,
        "role": role,
        "tv": int(token_version or 0),
        "exp": datetime.now(timezone.utc) + timedelta(days=7)
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


async def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)) -> dict:
    """Dependency to get the current authenticated user from JWT token.

    In addition to signature + expiry, we also confirm the user still
    exists and that the token's `tv` matches the user's current
    `token_version`. This makes the app revoke an existing session as
    soon as the user is deleted or their password is changed (user ask,
    Dec 2026) — the frontend 401 interceptor then clears the stored
    token and bounces the user to /login.
    """
    try:
        token = credentials.credentials
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")

    user_id = payload.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token")

    # One tiny projection fetch per request — users collection is small
    # (≤~1000 docs) and keyed by `id`, so this stays cheap.
    user_doc = await db.users.find_one(
        {"id": user_id},
        {"_id": 0, "id": 1, "token_version": 1},
    )
    if not user_doc:
        # Account was deleted while this token was still valid.
        raise HTTPException(status_code=401, detail="Account no longer exists")

    token_tv = int(payload.get("tv") or 0)
    user_tv = int(user_doc.get("token_version") or 0)
    if token_tv != user_tv:
        # Password changed (or sessions were explicitly revoked) since
        # this token was issued.
        raise HTTPException(status_code=401, detail="Session expired, please sign in again")

    return payload


# Staff emails explicitly granted write access to the Products tab (and
# QC Packaging CRUD, which is driven from the same page). Business rule
# is "only this named person", not a role, so we keep it as a hardcoded
# allowlist. Mirror this in frontend/src/utils/auth.js.
PRODUCTS_STAFF_ALLOWLIST = {"samrathsalunke2@gmail.com"}


def can_edit_products(user: dict) -> bool:
    """True for admin, or for staff on the Products allowlist."""
    if not user:
        return False
    if user.get("role") == "admin":
        return True
    if user.get("role") == "staff":
        return (user.get("email") or "").lower() in PRODUCTS_STAFF_ALLOWLIST
    return False


def generate_referral_code() -> str:
    """Generate a unique 5-digit referral code"""
    return ''.join(random.choices(string.digits, k=5))


def get_db():
    """Dependency that returns the database instance"""
    return db


# Role code -> display label used in the "last modified by" marker
_ROLE_LABELS = {
    "admin": "Admin",
    "staff": "Staff",
    "field_team": "Field Team",
    "retailer": "Retailer",
}


async def build_modified_marker(current_user: dict) -> dict:
    """Return the standard `last_modified_*` fields for indent/order updates.

    - `last_modified_at`: UTC ISO timestamp
    - `last_modified_by_role`: raw role code (admin/staff/field_team/retailer)
    - `last_modified_by_role_label`: human-readable label
    - `last_modified_by_name`: user's company/display name (falls back to email)
    - `last_modified_by_id`: user id
    """
    role = current_user.get("role", "")
    user_id = current_user.get("user_id", "")
    email = current_user.get("email", "")
    display_name = email
    try:
        user_doc = await db.users.find_one(
            {"id": user_id},
            {"_id": 0, "company_name": 1, "name": 1}
        )
        if user_doc:
            display_name = user_doc.get("company_name") or user_doc.get("name") or email
    except Exception:
        pass

    return {
        "last_modified_at": datetime.now(timezone.utc).isoformat(),
        "last_modified_by_id": user_id,
        "last_modified_by_role": role,
        "last_modified_by_role_label": _ROLE_LABELS.get(role, role.title() if role else "Unknown"),
        "last_modified_by_name": display_name,
    }


# Store recent errors for diagnostics (in-memory, last 100 errors)
recent_errors = []
MAX_ERROR_LOG = 100

# Track system health metrics
system_health_metrics = {
    "startup_time": datetime.now(timezone.utc).isoformat(),
    "total_requests": 0,
    "total_errors": 0,
    "total_db_errors": 0,
    "last_db_error": None,
    "consecutive_db_failures": 0,
    "uptime_checks": [],
    "environment": os.environ.get("ENVIRONMENT", "unknown")
}


async def persist_error_log(error_data: dict, is_critical: bool = False):
    """Persist errors to MongoDB error_logs collection for cross-environment analysis"""
    try:
        error_data["persisted_at"] = datetime.now(timezone.utc).isoformat()
        error_data["is_critical"] = is_critical
        error_data["environment"] = os.environ.get("ENVIRONMENT", "production")
        error_data["server_id"] = os.environ.get("HOSTNAME", "unknown")
        
        await db.error_logs.insert_one(error_data)
        
        # Keep only last 5000 logs in DB
        count = await db.error_logs.count_documents({})
        if count > 5000:
            oldest = await db.error_logs.find({}, {"_id": 1}).sort("timestamp", 1).limit(count - 5000).to_list(count - 5000)
            if oldest:
                await db.error_logs.delete_many({"_id": {"$in": [o["_id"] for o in oldest]}})
    except Exception as e:
        logger.error(f"Failed to persist error log: {e}")


async def log_connection_stats():
    """Log MongoDB connection pool statistics"""
    try:
        server_info = await client.server_info()
        logger.info(f"MongoDB connected: version {server_info.get('version', 'unknown')}")
    except Exception as e:
        logger.error(f"MongoDB connection check failed: {e}")


async def safe_db_query(query_coro, error_message: str = "Database temporarily unavailable"):
    """
    Wrapper for MongoDB queries that handles timeouts and connection errors gracefully.
    
    Usage:
        results = await safe_db_query(
            db.collection.find({}).to_list(1000),
            "Failed to fetch products"
        )
    """
    try:
        return await query_coro
    except asyncio.TimeoutError:
        logger.error(f"Database timeout: {error_message}")
        raise HTTPException(status_code=503, detail=f"Database timeout: {error_message}")
    except Exception as e:
        logger.error(f"Database error: {error_message} - {str(e)}")
        raise HTTPException(status_code=503, detail=f"Database temporarily unavailable: {error_message}")


# ============================================================================
# Deleted-invoice dispatch exclusions (user ask, Dec 2026)
# ============================================================================
# When a retailer invoice is deleted via DELETE /retailer-invoices/{id} its
# linked dispatches have `invoice_id` cleared. The dispatch rows themselves
# are intentionally kept (never delete real data) which means the P&L and
# revenue graphs double-count what's actually cancelled business.
#
# Fix: every read that aggregates retailer_dispatches for "sales / revenue
# / graph" purposes must exclude:
#   (a) dispatches explicitly flagged `invoice_deleted: true` (new path -
#       set at delete time)
#   (b) dispatches with no `invoice_id` whose id appears in
#       `deleted_invoices_audit.dispatch_ids` (legacy path - covers invoices
#       that were deleted BEFORE the flag was introduced, so existing data
#       is handled WITHOUT us having to backfill rows).
#
# Call `get_deleted_invoice_dispatch_ids(db)` once per request and pass the
# resulting set to `apply_deleted_invoice_filter(query, deleted_ids)` so
# every aggregation sees the same exclusion list.
# ============================================================================


async def get_deleted_invoice_dispatch_ids(db_instance) -> set:
    """Return the set of dispatch ids that must be excluded from P&L /
    revenue / graph calculations because the invoice they belonged to
    has been deleted.

    Only returns ids for dispatches that are currently UN-linked to any
    invoice (i.e. `invoice_id` is None/missing) so that if an admin later
    re-invoices these dispatches via a new POST /retailer-invoices, they
    automatically re-enter P&L without needing a backfill job.
    """
    ids: set = set()
    cursor = db_instance.deleted_invoices_audit.find(
        {}, {"_id": 0, "dispatch_ids": 1}
    )
    all_audit_dispatch_ids: list = []
    async for row in cursor:
        for did in (row.get("dispatch_ids") or []):
            if did:
                all_audit_dispatch_ids.append(did)

    if not all_audit_dispatch_ids:
        return ids

    # Only exclude dispatches that remain UN-linked. If a dispatch now
    # points at a (new) invoice, the re-invoicing should pull it back
    # into P&L - the audit row from the earlier delete is historical.
    cursor = db_instance.retailer_dispatches.find(
        {
            "id": {"$in": list(set(all_audit_dispatch_ids))},
            "$or": [
                {"invoice_id": None},
                {"invoice_id": ""},
                {"invoice_id": {"$exists": False}},
            ],
        },
        {"_id": 0, "id": 1},
    )
    async for d in cursor:
        if d.get("id"):
            ids.add(d["id"])
    return ids


def apply_deleted_invoice_filter(query: dict, deleted_dispatch_ids) -> dict:
    """Augment a Mongo filter on retailer_dispatches so that:
      (a) dispatches with `invoice_deleted: true` are skipped;
      (b) dispatches whose id is in `deleted_dispatch_ids` are skipped.
    Safe to call with an empty set; just adds the (a) clause.
    """
    deleted_dispatch_ids = deleted_dispatch_ids or set()
    out = dict(query or {})
    # Preserve any existing `invoice_deleted` filter the caller already set.
    if "invoice_deleted" not in out:
        out["invoice_deleted"] = {"$ne": True}
    if deleted_dispatch_ids:
        existing_id = out.get("id")
        # Preserve any existing $in / value filter on id.
        if isinstance(existing_id, dict) and "$nin" in existing_id:
            existing_id["$nin"] = list(set(list(existing_id["$nin"]) + list(deleted_dispatch_ids)))
        elif isinstance(existing_id, dict):
            existing_id["$nin"] = list(deleted_dispatch_ids)
        elif existing_id is None:
            out["id"] = {"$nin": list(deleted_dispatch_ids)}
        else:
            # id already set to a single value: AND the two together.
            out["$and"] = [
                {"id": existing_id},
                {"id": {"$nin": list(deleted_dispatch_ids)}},
            ]
            out.pop("id", None)
    return out


def filter_deleted_invoice_dispatches(dispatches, deleted_dispatch_ids) -> list:
    """Python-side filter for places that have ALREADY fetched the
    dispatch list (so we can keep the existing query but still trim the
    deleted ones). Mirrors `apply_deleted_invoice_filter` for memory-side
    use.
    """
    deleted_dispatch_ids = deleted_dispatch_ids or set()
    out = []
    for d in dispatches:
        if d.get("invoice_deleted") is True:
            continue
        if d.get("id") in deleted_dispatch_ids:
            continue
        out.append(d)
    return out
