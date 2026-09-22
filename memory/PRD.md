# FreshFlow — Product Requirements Document
_Last updated: 2026-02 (this session)_

## Original Problem Statement
Full-stack quick-commerce / retail operations platform for FreshFlow India. Handles indent generation, dispatches, invoicing, payments, forecasting, DPR, Ninjacart QC reconciliation, role-based ticketing, and multi-language retailer/field-team portals.

## User Personas
- **Admin** — top-level operator running dashboards, invoices, procurement, payments, tickets.
- **Staff** — creates and tracks internal tickets, monitors dispatches.
- **Field Team** — resolves assigned tickets, executes on-ground tasks.
- **Retailers** — place orders, view invoices; language support Hindi/Marathi/English.

## Core Requirements (Static)
1. Retail launch = **18 Mar 2026**. All financial cards default to "since launch".
2. Zero double-counting in payments / bulk reconciliation.
3. Role-gated ticketing with append-only audit log.
4. Object-Storage for uploads (never Base64 in Mongo).
5. Preview vs Production: always confirm environment before debugging data issues.

## Recent Changes (this session)
- **2026-02**: **Dispatch Planning v3: category collapse + product defaults + dispatch autofill**
  - **Category collapse/expand**: Each category header (Vegetables/Fruits/Leafy/Exotic/Sprouts/Flowers/Other) is now a clickable toggle with chevron. Rows are hidden until expanded; helpful on days with 60+ products.
  - **Product-level Default Variant + Default MRP columns** added next to Planned Qty:
    - Auto-populated from yesterday's most-used variant per product and its most-common MRP (backend now computes `default_variant_by_p` and `default_mrp_by_p` from previous day's `retailer_dispatches`).
    - When staff changes Default Variant, cascades to every retailer sub-line that was matching the old default; retailers with a distinct variant kept as-is.
    - When staff changes Default MRP, cascades to every retailer sub-line whose variant matches the current default; retailers with a distinct variant keep their own MRP.
    - When a retailer's variant is changed to something different from the product default, their MRP is auto-blanked so staff must fill it (prevents MRP mismatches).
  - **Save-time MRP validation**: both client and backend reject saves when any retailer line has `planned_qty > 0` but `mrp <= 0`. Backend returns structured 400 with `missing_mrp_lines` for surfacing in the UI.
  - **Dispatch form auto-fill**: `openDispatchModal` in `RetailerOrders.js` now fetches `GET /api/dispatch-plans/for-retailer` on open and pre-fills each item's variant, supplied qty, and MRP from the saved plan. Multiple plan lines per product (from "+ Add another variant") expand into multiple dispatch rows automatically; the primary row keeps `indent_qty`, extra rows carry `indent_qty=0`. A toast confirms `Auto-filled N line(s) from Dispatch Plan`.
  - Verified via curl: `default_variant='Half Dozen'` / `default_mrp=35` populated for Banana on 2026-09-22 (from 2026-09-21 dispatches); save with `mrp=0` rejected with 400 + missing_mrp_lines detail; `for-retailer` endpoint returns the correct line for the retailer.
  - Files: `/app/backend/routes/dispatch_planning.py`, `/app/frontend/src/components/DispatchPlanning.jsx`, `/app/frontend/src/pages/admin/RetailerOrders.js`.

- **2026-02**: **Dispatch Planning v2: refinements**
  - Products now grouped by real category (Vegetables/Fruits/Leafy/Exotic/Sprouts/Flowers/Other) — backend was defaulting all products to "Other" because indent items don't carry category; now enriched from `products` collection. Verified: 67 products for 2026-09-23 split as Vegetables 37, Fruits 9, Exotic 10, Sprouts 4, Flowers 7.
  - Retailer sub-rows collapsed by default; user expands per product with chevron click.
  - New **VariantCombobox** replaces the plain text input: autocompletes as staff types, showing yesterday-dispatched variants at the top (highlighted with a "recent" chip) followed by all packaging variants matching the product's unit. Backend returns `variant_options` and `recent_variants` per product.
  - New **BlankableNumberInput** lets staff clear qty/MRP to blank (fixed the "can't delete 0" bug) — internally stores string, sends parsed number on save.
  - **Add another variant**: when a retailer's summed planned qty < indent qty, a `+ Add another variant` chip appears below the variant cell on the retailer's last line. Clicking adds a sub-line for the same retailer with its own qty/variant/MRP; sub-lines show `↳ same retailer` and a small trash-icon to remove. Backend `dispatch_plans.retailers` can now carry multiple entries per `retailer_id`; `for-retailer` autofill endpoint yields one dispatch line per sub-line automatically.
  - Files: `/app/frontend/src/components/DispatchPlanning.jsx`, `/app/backend/routes/dispatch_planning.py`.

- **2026-02**: **Dispatch Planning Tab (new module)**
  - New sub-tab "Dispatch Planning" added between "Stickers & MRP" and "Rate Changes" on Admin > Retailer Orders > Daily Requirement. Purpose: staff pre-plans per-product dispatch qty, tweaks retailer allocation / variant / MRP before creating actual dispatches, so surplus/deficit against indents is caught early and the dispatch form auto-fills instead of manual entry.
  - **Frontend** (`/app/frontend/src/components/DispatchPlanning.jsx`): expandable product rows grouped by category. Top row shows `# | Product | Variant Mix (auto) | Indent Total | Planned Qty (edit) | Surplus/Deficit chip (green/red/gray)`. Expanded child shows per-retailer `Retailer | Indent Qty | Planned Qty (edit) | Variant (edit) | MRP (edit)`. Includes search + auto-expand all + dirty-tracked Save button.
  - **Backend** (`/app/backend/routes/dispatch_planning.py`, 3 endpoints):
    - `GET /api/dispatch-plans?date=` — aggregates indents for the date -> product -> retailer breakdown, overlays saved `dispatch_plans` docs, auto-fills variant name from `qc_packaging` and MRP from `daily_mrp` (with fallback to sticker overrides).
    - `POST /api/dispatch-plans/save` — bulk upserts by (plan_date, product_id) into `dispatch_plans` collection.
    - `GET /api/dispatch-plans/for-retailer?date=&retailer_id=` — returns flat list of {product_id, variant, planned_qty, mrp} lines for auto-filling the dispatch form. **Not yet wired into dispatch form** (Phase 2).
  - Router registered in `server.py` under `/api` prefix.
  - Verified via curl on preview: 28 products loaded for 2026-09-22 with per-retailer indent qty, variants (from packaging), and MRPs (₹90 Avocado, ₹12 Baby Potato, ₹51 Banana Half Dozen etc.).

- **2026-02**: **Field Team: Order Modification History in Today's Orders Modal**
  - Field Team Dashboard > Today's Orders / Yesterday's / Tomorrow's — Retailer List modal now shows the same "Modified by X (name) • date, time" or "Created • date, time" marker as the admin panel, so field team members are aware of who last touched any of their retailer's orders.
  - Per-retailer aggregation now tracks the MOST RECENT activity across that retailer's indents (max of `last_modified_at || created_at`), plus the modifier's role label and display name. Rendered as an italic marker below the existing "Generated by X" chip. Uses IST timezone formatting matching admin.
  - No backend change required: `/api/field-team/retailer/{rid}-indents` already returns raw indent docs with `last_modified_at / last_modified_by_role / last_modified_by_role_label / last_modified_by_name` (written by the shared `build_modified_marker` helper across admin/retailer/field_team paths).
  - Files: `/app/frontend/src/pages/field_team/Dashboard.js`.

- **2026-02**: **Wastage Dashboard: Search + S.No.**
  - Wastage Dashboard products detail table (per-date drill-down) now has: a product-name search input with clear button above the table, and a `#` serial number column as the first column. Existing sortable column headers (product, opening, purchase, dispatch, closing, closing value, wastage, wastage value, %) remain untouched. TOTAL footer row updated to colSpan={2} to accommodate the new column. Search filter is combined with the existing sort so results respect both.
  - Files: `/app/frontend/src/pages/admin/WastageDashboard.js`.

- **2026-02**: **Stock Status: Search + Sort + S.No.**
  - Admin Stock Status > Daily Stock Status table now has: (1) a search input in the header that filters by product name, (2) clickable sortable column headers for Product / Opening / Price / Purchase / Dispatch / Closing / Wastage / % / Status with ascending-descending toggle and ▲▼/↕ indicators, (3) a "#" serial number column as the first column. TOTAL row updated to colSpan={2} to accommodate.
  - Closing sort uses computed `available = opening + purchase - dispatch` when the row is not yet closed so open rows still sort meaningfully.
  - Files: `/app/frontend/src/pages/admin/StockStatus.js`.

- **2026-02**: **DPR: Re-Add Deleted Items After Reload**
  - Admin Retailer Orders > Daily Requirement > Edited List: previously a deleted item was gone forever after Save + reload (the client-side `deletedItems` state got wiped). Purchase teams working across shifts couldn't restore an item once removed.
  - Fix: on every load of a saved DPR (and on toggling back into the Edited List tab), compute `deletedItems = Original (from indents) - Saved (edited list)` by `productId` diff. The existing "Deleted items (N): + Re-add item... / Re-add All" UI now stays populated across sessions so any item can be brought back with a single click, preserving the same shape as the other rows.
  - Re-added items are prepended to `dailyReqData` so they appear at the **top of their category group** (Veg re-add goes to top of Veg; Fruit re-add goes to top of Fruit) since `groupedPurchaseData` preserves insertion order per category.
  - Files: `/app/frontend/src/pages/admin/RetailerOrders.js`.

- **2026-02**: **Wastage % Formula Update: Wastage / (Wastage + Purchase)**
  - Admin Daily Dashboard > Daily P&L Breakdown: wastage % chip now uses `wastage / (wastage + purchase) * 100` instead of `wastage / purchase * 100`. Applied to all 8 display spots (QC L1 row, QC customer, Retail L1 row using net COGS, Retail customer, All-view day row, All-view QC sub-row, All-view Retail sub-row, All-view customer sub-row) plus the totals row in the retail-only P&L table.
  - Guarded against divide-by-zero: chip shows 0% when both wastage and purchase are zero.

- **2026-02**: **Retail Daily P&L Row Alignment**
  - Admin Dashboard > Daily P&L Breakdown: the "Date / Vertical / Customer" column previously wrapped inconsistently — rows with a "(Net of ₹X rejection)" chip took 2-3 lines while rows without stayed 1 line, making the table hard to read.
  - Restructured the L1 date row (retail-only and QC-only tabs) and the Retail / QC vertical rows (All tab) into a stacked 2-line layout: line 1 shows icon + date/name, line 2 shows `(N customers)` with the optional `Net of ₹X rejection` chip inline. Added `whitespace-nowrap` on the cell and `align-middle` so number columns center vertically. All rows are now uniform height.

- **2026-02**: **H Mart Invoice HMX-INV-06SEP2026-001: Data Correction**
  - The invoice header had stale rejection totals (rejection_amount=110, total_mrp_value=1610 = gross - 110) while its items[] all showed rejected_qty=0 — a data drift from an earlier `sync_invoice_rejection_amount` call.
  - Recomputed header from items[] (canonical source for H Mart's model where MRP=gross, rejections tracked separately as CNs):
    - `rejection_amount`: 110.0 → 0.0 (matches items)
    - `total_mrp_value`: 1610.0 → 1720.0
    - `commission_amount`: 241.5 → 258.0 (15% of 1720)
    - `net_payable`: 1368.5 → 1462.0
    - `final_payable` derived: 1462.0 - 488.75 (CN sum) = 973.25
    - `remaining_amount`: 113.25, `payment_status`: partial
  - Payment Summary for H Mart now totals Net Due = **₹3062.75** (was ₹2969.25) — matches user's expected ₹3062.
  - Root-cause note (not fixed globally): `sync_invoice_rejection_amount` (line 1907) does `net_mrp_value = gross_value - total_rejection_value`. This is correct for the 248 invoices across the system that follow the "deduct rejection from MRP" model, but wrong for H Mart's "MRP = gross, rejection via CN" model. Left as-is to avoid breaking 248 other invoices; a per-retailer `deduct_rejection_from_mrp` flag would be the right architectural fix.

- **2026-02**: **fix-sync-issues Also Repairs Stale Rolled-Up Totals**
  - `POST /retailer-credit-notes/fix-sync-issues` no longer skips invoices where the `credit_note_adjustments` entries are already present but the rolled-up `total_credit_adjusted` / `final_payable` / `payment_status` are stale. Those are now repaired using `total_credit_adjusted = sum(adjusted_amount)`, `final_payable = net_payable - total_credit_adjusted`, `remaining_amount = max(0, final_payable - paid_amount)`, and a refreshed `payment_status`.
  - Response summary now splits `invoices_fixed` into `invoices_fixed_missing_cn_entries` (original case) and `invoices_fixed_stale_totals_only` (new case). Each `fixed_details` entry carries `fix_type: "missing_cn_entries" | "stale_totals_only"`.
  - Live dry-run on preview DB: 608 CN-attached invoices → 13 missing entries + 563 stale-totals fixes + 32 already correct + 0 not found.

- **2026-02**: **Credit Note Adjust + Payment Record: Recompute final_payable / total_credit_adjusted (write + read)**
  - `POST /retailer-credit-notes/adjust` (invoice `$set` block) now merges new CN entries into the canonical `credit_note_adjustments` array, recomputes `total_credit_adjusted = sum(adjusted_amount)`, `final_payable = net_payable - total_credit_adjusted`, `remaining_amount`, and refreshes `payment_status` — mirroring the reconcile endpoint and the payment-delete path.
  - `POST /retailer-invoices/{id}/payment` (`record_invoice_payment`) does the same: appends canonical `credit_note_adjustments`, recomputes `total_credit_adjusted` / `final_payable` / `remaining_amount` / `payment_status` from the merged array. `paid_amount` is now cash-only (aligned with reconcile's assumption); credit is tracked separately via `total_credit_adjusted`.
  - **Read-time derivation** (safety net against future drift):
    - `compute_invoice_payment_buckets` (~line 162): derives `total_credit_adjusted` by summing `adjusted_amount` (fallback `amount`) across `credit_note_adjustments`; falls back to the stored aggregate only when the array is empty (legacy invoices).
    - `compute_retailer_payment_summary` (~line 10253): same derivation applied per-invoice and to totals. `final_payable = max(0, net_payable - derived_credit_adjusted)` is always computed at read time — never trusts the stored `final_payable` value alone.
  - New regression tests in `/app/backend/tests/test_credit_note_derive_final_payable.py` (5 cases: fresh array, empty array fallback, missing fields, legacy `amount` key alias, non-dict entries). All passing.
  - Verified via curl on retailer `jameel@gmail.com`: 9 invoices with mixed CN adjustments → zero final_payable mismatches vs derived `net_payable - total_credit_adjusted`.

- **2026-02**: **Retailer Payment Summary: Remove Reject Column (match Admin closer)**
  - Removed the `Reject` column from the retailer Payment Summary modal (header, row cells, TOTALS footer, and CSV export headers/rows). Rejection amount is already baked into MRP so the column was redundant on the retailer side.
  - Retailer columns now: `#, Date, Invoice #, Gross, MRP, Comm., Payable, CR Adj, Final, Paid, Net Due, Status`. Empty-state colSpan reduced from 13 → 12. TOTAL row unaffected (no rejection td anymore).
  - Behavior unchanged: default = pending invoices only; date range picker → shows all invoices with paid/partial/pending status chip.

- **2026-02**: **Retailer Payment Summary: Date-Aware Toggle + Status Column**
  - Default open (no dates picked): only pending invoices — mirrors admin.
  - When the user applies a date range: fetch ALL invoices in that window with paid/pending/partial status.
  - Added a new **Status** chip column at the end of the table: green for Paid, amber for Partial, red for Pending. TOTAL row's colSpan updated so alignment holds. data-testid `payment-summary-status-{invoice_number}`.
  - Hint text next to the date pickers now reads "Showing pending invoices only" by default and "Showing all invoices in selected range with paid/pending status" when dates are set.

- **2026-02**: **Retailer Portal Payment Summary → Pending-Only (Match Admin)**
  - Retailer portal Home → Summary button now shows only invoices whose status is not `paid`, matching the admin Payment Summary popup exactly. Fully paid invoices are hidden.
  - No default 30-day range on open — pulls all pending invoices for the retailer regardless of date. Date pickers still available inside the modal to narrow further.
  - Added inline hint `Showing pending invoices only` next to the date pickers.
  - Backend: added optional `unpaid_only` param to `GET /api/retailer-payment-summary` and `GET /api/field-team/retailer/{id}/payment-summary` (defaults to `false` for backward-compat). Retailer/Field-Team frontends always pass `true`.
  - Verified via curl (retailer jameel): 34 invoices without filter → 6 pending with `unpaid_only=true`.

- **2026-02**: **Admin Retailer Orders: Avg Net Sales & Rejection % Respect Rejection Loss Date Pickers + New Column**
  - The two summary cards (Avg Net Sales, Rejection %) sitting under Rejection Loss on the Retailers tab now respect the Rejection Loss date pickers. If the pickers are left at their defaults (RETAIL_LAUNCH_DATE → today) the classic "15 oldest of last 21 delivered days" logic is preserved; if the user changes either picker, the cards recompute across ALL delivered days inside the selected range.
  - Card labels, hint text, and both drilldown modal titles/copy update to reflect either "(15d)" or "(Selected Range)" so it's obvious what is being shown.
  - Added new column **Avg Sales Per Retailer / Qty** to the Avg Net Sales modal (visible only in All Retailers mode) computed as `netSales / retailerCount` and `netQty / retailerCount` per row. data-testid `avg-net-sales-per-retailer-header` / `-DATE`.

- **2026-02**: **Daily P&L: Purchase % Column + Color-Coded Wastage & Purchase %**
  - Purchase column now shows a small `(X.X%)` next to the absolute value, computed as `purchase / sales`. Applied to L1 date row (QC, Retail, All), L3 customer row (all modes), and TOTAL footer.
  - Added color-coding helpers (`wastagePctClass`, `purchasePctClass`) at the top of Dashboard.js:
    - Wastage: `<=5%` dark green, `<=10%` light green, `10-20%` orange, `>20%` red.
    - Purchase: `<=40%` dark green, `40-60%` orange, `>60%` red.
  - Wastage and Purchase percentages are now colored per those thresholds so bad ratios pop instantly. Commission % stays neutral gray (unspecified by user).

- **2026-02**: **Daily P&L: Inline % on Wastage & Commission Columns**
  - Wastage cells now show a small `(X.X%)` next to the absolute value, computed as `wastage / purchase` on every level (L1 date, L3 customer, TOTAL footer) across all three subtabs. Uses `retail_net_cogs` for the retail L1 denominator.
  - Commission cells (retail only) get `(X.X%)` next to the value, computed as `commission / sales` (sales already net of rejection since that's how the P&L is aggregated). Applies to L1 date row, L3 customer row, and TOTAL footer.
  - Percentages only render when both wastage/commission > 0 AND the denominator > 0, so blank/dash rows stay clean.

- **2026-02**: **Daily P&L Table Color Polish (Retail subtab)**
  - P&L/Retailer column now uses green when positive (was indigo) and red when negative — matches the semantic used elsewhere.
  - ₹/Unit column got the same conditional coloring applied across L1 date rows (All / QC / Retail modes), L3 customer rows, and the TOTAL footer. Positive = green, negative = red. L4 item rows already had it.

- **2026-02**: **Daily P&L Breakdown - New "P&L/Retailer" Column (Retail subtab)**
  - Added a new right-most column **P&L/RETAILER** on the Daily P&L Breakdown table, visible only when the Retail subtab is active.
  - Value on each date row = `Gross P/L ÷ number of distinct retail customers with orders that day` (falls back to `-` when no retailer received an order).
  - Rows: L1 date row shows the computed per-retailer P&L (indigo/red); L3 per-retailer row shows its own Gross P/L (since it's already one retailer); L4 item detail rows show `-`; totals footer shows `totalGross ÷ sum of daily retailer counts` (weighted avg).
  - Unsold-wastage rows' trailing colSpan widened by 1 on retail mode so alignment stays perfect.
  - Frontend compiles clean; visible via data-testid `dpl-retail-pl-per-retailer-header` and per-date cells.

- **2026-02**: **Dashboard Analytics 1000-Cap Sweep**
  - Followed up on the customer P&L cut-off fix with a full audit of `.to_list(1000)` calls in `dashboard_analytics.py`.
  - Fixed the following date-bounded / unbounded-collection queries by switching to `.to_list(None)`:
    - Line 604/607: per-day qc_dispatches + retailer_dispatches inside the daily stock-status helper.
    - Line 890 (invoices): pending-payments pull was capped despite scanning the entire invoices collection.
    - Line 3206: procurements in the P&L Excel export path.
    - Line 3597: 7-day historical price scan (300 products x 7 days = 2100, was truncating at 1000).
    - Lines 3512/3519/3525, 3777/3784, 3822/3827, 5238/5245/5251, 5864/5871: per-day daily_stock_status and procurement queries used by stock-status helpers.
    - Line 5412 (`daily_stock_status.history`) and Line 5459 (procurements history endpoint).
  - Remaining `.to_list(1000)` calls target the `products` catalog or a one-off admin migration and are safe.

- **2026-02**: **Customer P&L Missing Data After Aug 20**
  - Symptom: In production, the Dashboard → Customer → Retail → View Details → Customer P&L modal cut off around Aug 20 for retailers like Tamanna Mart and Jai Bhawani when the date range spanned wide (e.g. May 1 to Sep 29). Rows past Aug 20 were silently dropped.
  - Root cause: `/api/reports/pnl` in `dashboard_analytics.py` fetched retailer dispatches, procurements, and variable expenses with `.to_list(1000)`. With ~152 days × 33 retailers, retailer_dispatches easily exceeded 1000 records, and Mongo's natural order returned the oldest 1000, truncating everything after ~Aug 20.
  - Fix (backend): switched all three queries at lines 1372, 1407, 2224 to `.to_list(None)` (unlimited within the tight date filter). Verified: response now includes 142 daily rows (was ~112), 31 days on/after Aug 20, latest date Sep 19.
  - Fix (frontend `admin/Dashboard.js`): `loadCustomerDetail` was calling `/api/retailer-rejections` with `from_date`/`to_date` but the backend accepts `start_date`/`end_date`; also now passes `retailer_id` server-side instead of filtering client-side. Both align with the actual API signature and cap.

- **2026-02**: **Excess Credit Note Duplicate Handling**
  - Backend `/api/retailer-credit-notes/from-excess` duplicate check now matches on `original_invoice_id + source='excess_payment' + amount (rounded 2 dp)` (was previously just invoice+source). Duplicates return **HTTP 409** with a structured detail: `credit_note_number, amount, created_at, original_invoice_number`. Different amounts on the same invoice are now allowed.
  - Frontend `handleCreateExcessCreditNote`: on 409 with object detail, opens a new `AlertDialog` (`excess-cn-duplicate-dialog`) showing the existing CN number, amount, invoice, and creation time formatted in IST — instead of a plain toast.
  - Verified via curl: first ₹123.45 → 200; second ₹123.45 → 409 with full detail; third ₹222.99 → 200 (allowed).

- **2026-02**: **Retailer Indent Delete: Assigned Field Team Access**
  - Extended the delete permission for retailer-generated indents to include the *assigned* field team member (verified via `retailer.assigned_to`). Final matrix: **admin**, the **retailer owner**, and the **assigned FT member** may delete; other retailers, staff, and other FTs get a 403 with a clear message.
  - Backend (`retailer_portal.py` DELETE `/api/retailer-indents/{id}`): looks up `db.users` for `{id: retailer_id, role: retailer, assigned_to: current_user.user_id}` to authorize field-team deletes.
  - Verified via curl: FT (assigned) deleted successfully; FT (unassigned) got 403; staff got 403.
  - **Follow-up (frontend)**: FT dashboard does not yet expose a per-indent delete UI. Backend permission is ready; a delete button on the FT indent drill-down can be wired when needed.

- **2026-02**: **Procurement 1000-Row Cap Fix (Farmer Search)**
  - Symptom: On `admin/procurement`, filtering by a farmer name across a wide date range missed some purchases. The Procurement Preview showed "Showing X of 1000 purchases" — the frontend fetched at most 1000 procurements and filtered by farmer client-side, so any match beyond the first 1000 (e.g. Ganesh in June) was silently dropped.
  - Fix (backend `procurement_new.py`): Added a `farmer_name` query param that filters at the DB level via case-insensitive regex on both `farmer_name` and `products.farmer_name`. Default limit stays at **1000** to keep page loads fast; the cap only widens to 5000 **when a farmer_name is passed** (targeted deep search).
  - Fix (frontend `Procurement.js`): `loadData` now forwards the current `filters.farmerName` to the backend so the server does the heavy lifting; existing client-side filter kept as a safety net.
  - Verified via curl in preview: default fetch returns 1000 rows in ~350 ms; `farmer_name=ganesh` returns 4 rows spanning April and August.

- **2026-02**: **Last Modified Marker on Retailer Orders (Admin/Staff view)**
  - Every indent row in `admin/retailer-orders` now shows a small marker under the retailer name: `Modified by {Role} ({Name}) • dd MMM yy, hh:mm am/pm` when the order was edited, or `Created • dd MMM yy, hh:mm` when untouched.
  - Backend: added shared helper `build_modified_marker` in `dependencies.py` that returns `{last_modified_at, last_modified_by_id, last_modified_by_role, last_modified_by_role_label, last_modified_by_name}` and stamps it on every retailer-indent update path — admin/staff PUT (`retailer_indents.py`), retailer/upsert PUT+POST (`retailer_portal.py`), and field-team upsert (`field_team.py`).
  - Verified end-to-end via curl: admin PUT stamps the marker with role "Admin" and name "Admin User".

- **2026-02**: **DPR Pending Stock Timezone Off-By-One Fix**
  - Symptom: On the Purchase page ("Calculated from indents for YYYY-MM-DD"), the "Pending Stock" column showed the wrong closing quantity for products whose previous 2 days had different closing values (e.g. Avocado showed 1.6 kg from Sep 9 instead of 0.00 kg from Sep 10). Discrepancy only surfaced on products with a big day-over-day change.
  - Root cause: `RetailerOrders.js` computed `prev = new Date(dailyReqDate + 'T00:00:00'); prev.setDate(prev.getDate()-1); prev.toISOString().split('T')[0]`. When the browser is in IST, parsing `2026-09-11T00:00:00` as local time yields `2026-09-10 18:30 UTC`; `toISOString()` then formats the UTC portion, producing `2026-09-09` — an accidental two-day shift.
  - Fix: switched to pure calendar-string math using `Date.UTC` + `setUTCDate` so the offset is timezone-independent. Verified with unit test across IST, year, and month boundaries.

- **2026-02**: **Payroll Period Bug Fix (Labor Costs)**
  - Fixed: A July salary paid on an August date was showing as "Paid" in August's payroll totals.
  - Backend (`/api/labour-costs/payroll` and `labour-payments/summary`): now matches payments strictly by explicit `period_from..period_to` when set. Falls back to `payment_date` only for legacy payments without period fields.
  - Frontend (`LaborCosts.js` payment modal): Added editable **"Payroll Period (this payment is FOR)"** From/To fields with amber-highlighted guidance so users can (a) tag new payments to the correct salary month regardless of disbursement date, and (b) fix historical payments where the period was recorded incorrectly via the "Details" → payment history → Edit flow.

- **2026-02**: **Ninjacart Payment Recon v2**
  - Added second required filter on column **AK (Status)** — only counts rows where `GRNStatus = Paid` AND `Status = Approved`. Skips Rejected / Re-Initiated / Pending retry rows. Fixes 3x inflation on retry dates (e.g. 8/18/2026 was ~₹61k, now ₹20,359.34).
  - Preview modal now shows a **Proc. Chg** column (col S) and computes real diff `= (CSV Amount − Processing Charge) − GRN Total`. Match / Short / Excess badge per row.
  - New collection **`qc_ninja_payment_recon`** persists per-date recon rows on apply (unique index on `grn_date`).
  - New endpoints: `POST /api/qc-payment-recon/bulk`, `GET /api/qc-payment-recon?from_date=&to_date=` (returns rows + totals: short/excess/net).
  - New **"Difference of Payments (Short / Excess)"** card at top of Saved GRN Records block. Reuses the same date filter picker. Collapsible with date-wise table. Includes CSV download.
  - **Ninjacart Dispatches Pending GRN** section is now collapsible (collapsed by default) so users reach the GRN payment table faster.

## Prioritized Backlog
### P0
- Refactor `RetailerOrders.js` (>22k lines), `QuickCommerce.js` (>7.7k lines), `Procurement.js`, `Dashboard.js` into smaller sub-components.

### P1
- E2E test Hindi + Marathi translations across Retailer and Field Team portals.
- Resolve recurring Preview vs Production environment confusion (process, not code).

### P2
- Legacy Python lint warnings in backend.
- Export payroll data (with incentives) to Excel/CSV.
- Aggressive mobile / data optimizations for Retailer / Staff / Field portals.
- WhatsApp Integration config panel for order notifications.

### P3
- Auto-sort retailers within a zone by area for optimal delivery routes.

## Test Credentials
See `/app/memory/test_credentials.md` — admin/staff/field/retailer accounts restored via bcrypt.

## Broken / Mocked
- None.
