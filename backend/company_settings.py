"""
Central source of truth for company / brand identity.

Every document the backend generates (invoices, revised invoices, indents,
dispatches, purchase orders, receipts, QC reports, wastage report, PDFs,
WhatsApp/share text, backup filenames) MUST read from the constants in this
module instead of hard-coding the brand name. The frontend fetches the same
values via GET /api/company-settings so React-side HTML/PDF generators stay
in sync.

Change the brand or contact details ONCE here and the entire app updates.
"""

# --- Brand ------------------------------------------------------------------
COMPANY_NAME = "VEZLO"
COMPANY_LEGAL_NAME = "VEZLO"           # Printed where legal entity is required
COMPANY_TAGLINE = "Fresh Fruits & Vegetables"

# --- Address ----------------------------------------------------------------
# Kept exactly as it was previously printed on invoices / receipts.
COMPANY_ADDRESS = (
    "M.NO. 1638,\n"
    "Taleranwadi, Kesnand Taluka - Haveli\n"
    "Pune - 412207\n"
    "Maharashtra"
)
COMPANY_ADDRESS_SINGLE_LINE = (
    "M.NO. 1638, Taleranwadi, Kesnand Taluka - Haveli, Pune - 412207, Maharashtra"
)

# --- Contact ----------------------------------------------------------------
COMPANY_PHONE = "9145000250"
COMPANY_EMAIL = "mrorganixmushroom@gmail.com"
COMPANY_STATE = "27-Maharashtra"

# --- Bank -------------------------------------------------------------------
BANK_NAME = "Cosmos Bank Co-Op Bank Limited"
BANK_ACCOUNT = "128100101946"
BANK_IFSC = "COSB0000128"
ACCOUNT_HOLDER = COMPANY_NAME

# --- Signatory --------------------------------------------------------------
AUTHORIZED_SIGNATORY = "Ankush K."

# --- Backup / file-name slug ------------------------------------------------
# Used in generated-file names (e.g. VEZLO_Backup_2026-02-10.xlsx)
FILE_SLUG = "VEZLO"


def as_dict() -> dict:
    """Return the public settings as a serialisable dict for the API."""
    return {
        "company_name": COMPANY_NAME,
        "company_legal_name": COMPANY_LEGAL_NAME,
        "company_tagline": COMPANY_TAGLINE,
        "company_address": COMPANY_ADDRESS,
        "company_address_single_line": COMPANY_ADDRESS_SINGLE_LINE,
        "company_phone": COMPANY_PHONE,
        "company_email": COMPANY_EMAIL,
        "company_state": COMPANY_STATE,
        "bank_name": BANK_NAME,
        "bank_account": BANK_ACCOUNT,
        "bank_ifsc": BANK_IFSC,
        "account_holder": ACCOUNT_HOLDER,
        "authorized_signatory": AUTHORIZED_SIGNATORY,
        "file_slug": FILE_SLUG,
    }
