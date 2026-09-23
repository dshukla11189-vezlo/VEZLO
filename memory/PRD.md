# Mr Organix (Vezlo) - PRD (Feb 2026)

## Product
Quick Commerce operations platform for a fresh produce supplier.
Handles retailer indents, dispatch planning, invoicing, QC/rejection recon,
credit-note lifecycle, payments, field team ops and forecasting.

## Personas
- Admin / Staff (backoffice)
- Field Team (visits retailers, records rejections, closes orders)
- Retailer (creates orders, views earnings/statement/credit notes)
- QC (records rejections/wastage)

## Recent milestones
- Dispatch Planning module (variant + MRP inheritance, auto-fill Dispatch Modal, "add another variant" per retailer).
- Dispatch Planning MRP input UX fixes: focus-selects existing "0", strips leading zeros ("020" -> "20"), blank-MRP validation removed both client and server side.
- Dispatch Modal auto-fill now uses **indent.indent_date** (not today) when calling the plan API - fixes cross-day plans not populating.
- **Retailer Final Summary tab overhauled (Feb 2026)**:
  - Columns simplified to `# | Date | Invoice # | Gross Value | Rejections | Net MRP | Commission`.
  - Default date range = retailer's first dispatch date -> today.
  - New backend endpoint `GET /api/retailer-invoices/earnings-summary` aggregates one row per **dispatch_date**, uses the same math as the Home page "Your Earnings" card: `(dispatch MRP by dispatch_date - rejection value by rejection_date) * commission % / 100`.
  - Header strip shows lifetime earnings totals that match the Home page number exactly.
  - Expandable rows preserve item-level supply vs rejection breakdown.

## Key backend endpoints (recent)
- `GET /api/dispatch-plans?date=YYYY-MM-DD` - plan for a date.
- `POST /api/dispatch-plans/save` - upsert plan (MRP is optional now).
- `GET /api/dispatch-plans/for-retailer?date=&retailer_id=` - dispatch modal auto-fill.
- `GET /api/retailer-invoices/final-summary` - admin reconciliation view (unchanged, keeps Payable / Credit Notes / Paid / Status columns).
- `GET /api/retailer-invoices/earnings-summary` - retailer earnings view (new, aligned with Home page).

## Open backlog
- P0: Refactor `RetailerOrders.js` (>22.9k lines) into sub-components.
- P1: E2E testing for Hindi/Marathi translations across Retailer + Field portals.
- P1: Add "Credit Adjusted" metric card on the Payment Summary so Payments + Pending + Credit Adjusted reconciles visually with Net Receivable.
- P2: Payroll export with incentives breakdown to Excel/CSV.
- P2: Mobile/data-frugal optimizations for Retailer/Staff/Field portals.
- P2: WhatsApp notifications configuration panel.
- P3: Route optimization within a zone by area.

## Tech stack (unchanged)
React 19 + FastAPI + MongoDB. Emergent LLM key for OpenAI GPT-4o. Emergent Cloud Object Storage.

## Files of interest
- `/app/frontend/src/pages/retailer/Dashboard.js` - Final Summary tab renders + earnings-summary call.
- `/app/frontend/src/components/DispatchPlanning.jsx` - dispatch planner UI.
- `/app/frontend/src/pages/admin/RetailerOrders.js` - massive admin file, holds Dispatch Planning tab and modal.
- `/app/backend/routes/retailer_portal.py` - retailer + earnings endpoints.
- `/app/backend/routes/dispatch_planning.py` - dispatch plan endpoints.
