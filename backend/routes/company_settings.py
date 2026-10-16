"""
GET /api/company-settings
=========================

Returns the current brand & contact details so the React app can inject them
into every HTML/PDF it generates. All values come from backend/company_settings.py
— the single source of truth. The endpoint is cheap and cache-friendly.
"""
from fastapi import APIRouter

from company_settings import as_dict

router = APIRouter(prefix="/api", tags=["Company Settings"])


@router.get("/company-settings")
def get_company_settings():
    """Public settings; no auth required so pre-login screens can read them."""
    return as_dict()
