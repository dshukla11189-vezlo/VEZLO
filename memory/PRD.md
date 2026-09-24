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
- **Procurement DELETE now heals wastage + COGS (Feb 2026)**:
  - Bug: after deleting a duplicate procurement, wastage figures stayed inflated because DELETE only reversed `products.current_stock`, never touched `daily_stock_status.purchase_qty/value`, and never triggered a COGS recompute.
  - Fix: `DELETE /api/procurement/{id}` now mirrors the UPDATE flow - decrements `purchase_qty`/`purchase_value` on the procurement date, recomputes `avg_price`, recalculates `wastage_qty`/`wastage_value`/`wastage_percent` for closed stock rows, updates `wastage_value` for open rows with existing wastage, and schedules `trigger_cogs_recompute_from_date` from the procurement date.
  - Added Wastage Dashboard UI: **Recalculate Wastage for Date** amber bar with a date picker + button. Wraps `POST /api/stock-status/recalculate-wastage-from-procurement?date=YYYY-MM-DD` so admins can heal a stale row in one click when historical data was already corrupted.
  - Regression test: `/app/backend/tests/test_procurement_delete_wastage.py`.
- **Dispatch Planning: Variant Pool + Auto-Allocation (Feb 2026)**:
  - Product row now holds a list of variant entries `[{planned_qty, variant, mrp}, ...]` instead of a single default variant + MRP. "Add another variant" opens more rows.
  - Product-level Planned Qty = sum of variant qtys (read-only chip).
  - New backend endpoint `POST /api/dispatch-plans/auto-allocate` runs the priority algorithm and returns retailer allocations:
    1. Gold retailers get their full indent (proportional if pool < sum(Gold indents))
    2. Every non-Gold retailer with indent > 0 gets 1 unit so nobody stays at 0
    3. Non-Gold filled to indent, priority = lowest lifetime rejection % for that (retailer, product)
    4. Surplus split 50/50 between Gold (equal share) and non-Gold (least rejection first)
    5. Variant assignment prefers giving a retailer their whole qty from a single variant
  - "Auto-Allocate" button per product; Save auto-allocates any product with variants but no retailer rows.
  - Retailer rows remain fully editable after allocation.
  - Duplicate variant names are blocked at the product level.
- Dispatch Planning module (variant + MRP inheritance, auto-fill Dispatch Modal, add-another-variant per retailer).
- Dispatch Planning MRP input UX fixes: focus-selects existing "0", strips leading zeros ("020" -> "20"), blank-MRP validation removed both client and server side.
- Dispatch Modal auto-fill now uses **indent.indent_date** (not today) when calling the plan API - fixes cross-day plans not populating.
- **Retailer Final Summary tab overhauled (Feb 2026)**:
  - Columns simplified to `# | Date | Invoice # | Gross Value | Rejections | Net MRP | Commission`.
  - Default date range = retailer's first dispatch date -> today.
  - New backend endpoint `GET /api/retailer-invoices/earnings-summary` aggregates one row per **dispatch_date**, uses the same math as the Home page "Your Earnings" card: `(dispatch MRP by dispatch_date - rejection value by rejection_date) * commission % / 100`.
  - Header strip shows lifetime earnings totals that match the Home page number exactly.
  - Expandable rows preserve item-level supply vs rejection breakdown.

## Key backend endpoints (recent)
- `GET /api/dispatch-plans?date=YYYY-MM-DD` - plan for a date, now includes product-level `variants[]`.
- `POST /api/dispatch-plans/save` - upsert plan with `variants[]` and `retailers[]`.
- `POST /api/dispatch-plans/auto-allocate` - runs priority allocation from variant pool.
- `GET /api/dispatch-plans/for-retailer?date=&retailer_id=` - dispatch modal auto-fill.
- `GET /api/dispatch-plans/retailer-categories` - fresh category map (chip only, no enforcement).
- `GET /api/retailer-invoices/final-summary` - admin reconciliation view (unchanged, keeps Payable / Credit Notes / Paid / Status columns).
- `GET /api/retailer-invoices/earnings-summary` - retailer earnings view (aligned with Home page).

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
