# VEZLO - PRD (Feb 2026)

## Recent (Dec 14, 2026) — Rejection "Issue Split" (Quality vs Sales) across all drilldowns
- **User ask**: for every rejection, compute `Days to Rejection = created_at − rejection_date`. If the gap is `<` the product's lifecycle days → "Product Quality Issue"; if `>=` → "Sales Issue". Lifecycle mapping: `low=3`, `medium=5`, `high=7`. Surface the split (a) under Rejection Loss → View Details at zone-level header (for both "All Retailers" / "All Retailers Except Churned" tabs) and at the product-level drill, and (b) on the Weekly Rejections chart "View Details".
- **Frontend `frontend/src/pages/admin/RetailerOrders.js`** — pure frontend change, no API touch.
  - New constant `LIFECYCLE_DAYS = {low:3, medium:5, high:7}` + `classifyRejection(rej)` useCallback that reads `productMap.get(rej.product_id).lifecycle_duration` (defaults to `medium`) and computes `days_to_rejection = floor((created_at − rejection_date)/86400000)` (unknown → bucket as Quality so admins see it).
  - New `IssueSplit` component (testids `issue-split`, `issue-split-quality`, `issue-split-sales`) — compact 2-chip renderer: amber dot "Quality  <qty> · <value> (<%>%)" + slate dot "Sales  <qty> · <value> (<%>%)" with full tooltip explaining the rule.
  - Aggregates `quality_qty / sales_qty / quality_value / sales_value` added to 4 useMemos: `rejLossGroupedRows` (bucket + zone + retailer), `rejLossProductRows` (L2), `adminRejectionDetailsData.productRows` + `adminRejectionDetailsGrouped` (category + subtype + product), and `adminRejectionDrilldownRetailers` (retailer breakdown inside chart's View Details).
  - New "Issue Split" column rendered on: Rejection Loss modal (grouped view bucket row, zone row, retailer row) and L2 product table; Admin Rejection Details modal (category header, subtype header, product table, retailer breakdown table).
- **Verified in preview** (admin login, full 2026-03-18 → 2026-12-14 window, 18,329 rejections):
  - Rejection Loss modal · Live bucket (40 retailers, 5 zones): Quality 3,126 (22%) ₹1,08,515 | Sales 10,816 (78%) ₹3,44,415 ✓
  - Zone row Pune East 1 (Hadapsar, 15 retailers): Quality 704 ₹21,801 (23%) | Sales 2,348 ₹63,672 (77%) ✓
  - Retailer rows + L2 product rows (Anjali Supermarket): Soaked Green Peas 100% Quality, Ivy Gourd 96% Sales — matches business intuition for lifecycle=low vs lifecycle=high ✓
  - Admin Rejection Details (chart's View Details): Fruits 16%/84%, Exotic 43%/57%, Vegetables 23%/77%, Sprouts 61%/39%, Flowers 6%/94%, Uncategorized 17%/83% ✓
  - 148 chip pairs rendered in the grouped Rejection Loss modal; 53 in a single-retailer L2 view — no regressions elsewhere.

## Recent (Dec 11, 2026) — Field team: "All Zones" indent cards + zone-split modal
- **User ask**:
  1. Any field-team agent should be able to see indent status across other zones.
  2. Below the existing Yesterday / Today / Tomorrow cards, add 3 more cards whose click opens the complete data split zone-wise with the "created by" badge (like the admin panel).
  3. Make the pop-up mobile-compact (fit a phone, no horizontal scroll) and show who generated each order (Retailer / Field Team / Admin / Auto) using the same badge pattern used elsewhere.
  4. Zones collapsed by default.
  5. The zone header carries indent count, qty total, and avg/retailer.
- **Backend `backend/routes/field_team.py`**: new `GET /api/field-team/org-indents-summary` (admin / staff / field_team only). Accepts either `date` or `start_date` + `end_date`. Returns org-wide `retailer_indents` enriched with the retailer's zone / area / shop name, per-row `total_qty` + `items_count`, and the admin-shape "created by" fields (`created_by_role`, `created_by_retailer`, `created_by_field_team`, `is_auto_generated`, `generated_by`, `generated_by_name`, `generation_basis`). Also returns a pre-computed `zone_summary` (indent_count / total_qty / retailer_count / avg_qty_per_retailer per zone) so the modal renders instantly.
- **Frontend `frontend/src/pages/field_team/Dashboard.js`**:
  - New state `orgIndents` / `orgZoneSummary` / `orgIndentsLoading` and a single `loadOrgIndents()` call on mount that pulls yesterday → tomorrow in one shot.
  - Derived `orgIndentStats` (per-day totals) and `orgZonesForModal` (collapsed-safe zone grouping with count / qty / unique retailers / avg qty per retailer).
  - 3 new cards below the existing top-3 (testids `ft-allzones-card-yesterday|today|tomorrow`), each showing "N indents · X qty" and a "Zone split" button (testid `view-allzones-{k}-btn`).
  - Mobile-first modal (testid `allzones-indents-modal`): fills the bottom on phones, caps at `sm:max-w-xl` on tablet+, header with emerald bar + mode tabs (Yes/Tod/Tom) + close. Zone headers are collapsible (chevron right → chevron down), collapsed by default. Each zone header carries "N indents · X qty · avg Y/ret". Expanded rows show shop + area + the same badge palette the admin panel uses (Retailer blue, Field Team teal, Auto purple, Admin rose).
- **Verified in preview** (mobile viewport 390×844, field-team login `gauravkangiri@gmail.com`, 4 seeded test indents across 2 zones + 4 creator types):
  - "All Zones · Today" card: 4 indents · 70 qty ✓.
  - Modal header: "All Zones · Today — 4 indents · 70 qty · 2 zones".
  - Collapsed state: 2 zone rows "Pune East 1 (Hadapsar) — 1 indents · 10 qty · avg 10/ret", "Pune West (Baner) — 3 indents · 60 qty · avg 20/ret" ✓.
  - Expanded state: Sham SM → **Retailer**, MG Mart → **Auto (Gaurav Kangiri)**, Bagwan → **Admin**, Welcome Supermart → **Field Team (Gaurav Kangiri)** — all 4 badges render in their admin-matching colours ✓.
  - Seed data deleted post-verification; no live data left modified.

## Recent (Dec 10, 2026) — Rate modal languages + Dispatch Planning exception rules
- **User ask (A)**: the Today's Rate Changes modal needs an English / Hindi / Marathi toggle (default Hindi) and an S.No. column.
- **User ask (B)**: Dispatch Planning needs an "Exception Rules" button before the search bar. First rule = "Assign Exactly as per Indent. No Extra Quantity"; admin can search/add/remove retailers, save, and from then on every auto-allocate run (line-item, all-products, or save-triggered) must serve those retailers first with exactly their indent qty, then auto-allocate the leftover to everyone else.

### Rate Changes modal (retailer side)
- **Backend `backend/routes/rate_changes.py :: get_todays_rate_changes`**: enriches each row with `product_name_hi` / `product_name_mr` from `products.name_hi` / `products.name_mr`, so the modal can render in any of the 3 languages without a second API call.
- **Frontend `frontend/src/pages/retailer/Dashboard.js`**: new state `rateChangesLang` (default `'hi'`), a `rateChangesCopy` dict with EN/HI/MR translations for header + empty state + button, a 3-pill language toggle in the modal header (EN / हि / म), and S.No. circles at the start of every row (numbered 1-based). Product name falls back to English when a Hindi/Marathi translation is missing so no row ever renders blank.
- **Verified in preview** (Jameel, 2026-12-10, 3 published rate changes): header shows "आज के रेट में बदलाव" by default with Hindi product names "करेला / हल्की हरी मिर्च / खीरा"; switching to Marathi gives "आजचे दर बदल" / "कारले / मिरची हलकी हिरवी / काकडी"; switching to English gives the originals. S.No. "1 / 2 / 3" visible on each row; "Got it" button localises accordingly.

### Dispatch Planning Exception Rules
- **Backend `backend/routes/dispatch_planning.py`**:
  - New collection `dispatch_exception_rules` (one doc per `rule_type`). Today supports `exact_as_indent` with a `retailer_ids` list.
  - New endpoints: `GET /api/dispatch-planning/exception-rules` and `PUT /api/dispatch-planning/exception-rules` (admin/staff only; PUT filters to retailer_ids that still exist as role=retailer).
  - `_run_auto_allocation` now accepts `exact_retailer_ids: set | None`. Exact retailers are sorted FIRST in `by_rej` (so they claim their indent before anyone else), then skipped by Step 3 round-robin extras and both Pass 2 phases. Net: they get exactly `min(indent_qty, stock)` and no more.
  - `auto_allocate_dispatch_plan` loads the rule once per call and passes it to `_run_auto_allocation`, so every trigger path — line-item auto-allocate, top-level "Auto-Allocate All", or Save-triggered re-allocate — honours the rule automatically.
- **Frontend `frontend/src/components/DispatchPlanning.jsx`**:
  - New "Exception Rules" button before the search bar (testid `exception-rules-btn`) with a live amber badge showing how many retailers are currently in the rule.
  - Two-panel modal: rule list (clickable card describing each rule) → rule editor (chips of current retailers with × remove, retailer search by shop / area / zone, checkbox list, Save).
  - Retailer picker now reads `company_name` as the display label (shop name) with `name` / `email` as fallbacks, and filters by `role === 'retailer'` client-side.
- **Verified in preview**:
  - API: `PUT /exception-rules` with retailer_ids=[Jameel] → `GET /exception-rules` returns it ✓; `GET` after `PUT [] ` is back to empty ✓.
  - End-to-end allocation test (`/dispatch-plans/auto-allocate`, 3 retailers, indents 10 / 5 / 5, stock pool 40, Jameel flagged exact):
    - Bagwan (exact): indent 10 → planned **10** (no extras ✓).
    - R2 (normal): indent 5 → planned **15** (5 indent + 10 extra ✓).
    - R3 (normal): indent 5 → planned **15** (5 indent + 10 extra ✓).
    - total_allocated 40 / pool 40 / unallocated 0 ✓.
  - UI: ticked Jameel in the modal, Save → "Exception rules saved" toast; the toolbar button now shows a "1" amber badge; after cleanup the badge disappears. No live data left in a modified state.

## Recent (Dec 10, 2026) — Rate Changes: 15-day supply window, Select All, flicker alert
- **User ask**:
  1. Rate Changes tab was listing products last supplied many days ago (e.g. Sweet Lime last sold 26 days back still showing on 11-Dec). Only show products supplied in the last **15 days**.
  2. Add a "Select All" button on the admin Rate Changes tab.
  3. On the retailer dashboard, the "Today's Rate Changes" pill should flicker when there are actual changes published, so the retailer notices. Clicking it opens the existing modal that lists only products whose rates changed.
- **Backend `backend/routes/rate_changes.py :: _compute_rate_changes`**: new `recent_supply_days=15` parameter. The function still looks back `lookback_days=30` to find a prior-price baseline, but now drops any product whose primary variant's `last_seen_date < target_date - 15 days` at emit time.
- **Admin frontend `frontend/src/pages/admin/RetailerOrders.js`**: new "Select All / Deselect All" `Button` next to the direction filter (testid `rate-changes-select-all-btn`). It operates on the currently-visible set (search + direction filter applied), flipping its label based on whether all visible rows are already ticked. The existing thead master checkbox is kept for small-screen use.
- **Retailer frontend `frontend/src/pages/retailer/Dashboard.js`**: pill gets a new `animate-rate-flicker` class whenever `todaysRateChanges.length > 0`.
- **CSS `frontend/src/index.css`**: new `@keyframes rate-flicker` that cycles the pill between amber-100 and red-100 (with matching border + soft red ring) every 0.9s. `.animate-rate-flicker` applies it. A `prefers-reduced-motion: reduce` guard disables the animation for motion-sensitive users.
- **Verified in preview** (2026-12-10):
  - Admin `/api/dpr/rate-changes?date=2026-12-11`: **44 → 18 products** (Sweet Lime last_dispatch=2026-11-15 dropped ✓, zero rows with `new_date < cutoff` ✓).
  - Admin Rate Changes sub-tab in `/admin/retailer-orders` now shows "19 products" (today) + "Select All" button; clicking ticks every visible row.
  - Published 3 test rate changes → logged in as retailer Jameel → pill shows **"Today's Rate Changes 3"** with computed `animation-name: rate-flicker` applied (playwright-asserted). Clicking the pill opens the modal with exactly those 3 products (Bitter gourd ↓₹20, Chilli Light Green ↓₹15, Cucumber ↓₹30), each with old/new/change-%.
  - Test publications unpublished afterwards; no live data left modified.

## Recent (Dec 8, 2026) — Auto-logout on user deletion / password change
- **User ask**: if a user is deleted, or an admin changes their password, any active sessions for that user should be signed out automatically.
- **Backend `backend/dependencies.py`**:
  - `create_token(user_id, email, role, token_version=0)` now embeds the user's current `token_version` as a `tv` JWT claim.
  - `get_current_user` now, after signature + expiry checks, does one small projection fetch on `db.users` ({id, token_version}) and raises 401 when either the user no longer exists (`"Account no longer exists"`) or the token's `tv` ≠ the user's stored `token_version` (`"Session expired, please sign in again"`).
- **Backend `backend/routes/auth.py :: login`**: passes `user.get("token_version", 0)` to `create_token`, so every freshly issued JWT is stamped with the current version.
- **Backend `backend/routes/users.py :: update_user`**: whenever `input.password` is supplied, increments `token_version` on the stored user doc, so every pre-existing JWT for that user becomes invalid on the next authenticated request.
- **Backend `routes/users.py :: delete_user`**: already deletes the user doc, which the new check in `get_current_user` turns into an instant 401 for anything that held a token.
- **Frontend**: no change needed. The existing axios response interceptor (`frontend/src/utils/api.js` ~L118-122) already clears `localStorage.token`/`user` and redirects to `/login` on any 401, so revocation is end-to-end.
- **Verified in preview** (admin creates an ephemeral staff user, logs them in, runs the 6-step scenario):
  1. `/me` with fresh token → **200** ✓
  2. Admin `PUT /users/{id} {password: 'newpass456'}` → 200 ✓
  3. `/me` with the pre-change token → **401 "Session expired, please sign in again"** ✓
  4. Login with new password → 200, `/me` with that token → 200 ✓
  5. Admin `DELETE /users/{id}` → 200 ✓
  6. `/me` with the still-valid new token → **401 "Account no longer exists"** ✓
  - Latency check: 5× `/me` round-trips over HTTPS → 80-170 ms each. Extra DB fetch is negligible.

## Recent (Dec 8, 2026) — Fixed Expenses sheet now carries monthly payroll
- **User ask**: in the downloaded P&L Excel, the Fixed Expenses sheet shows vendor rows but is missing the payroll amount for each month in the period.
- **Backend `backend/routes/dashboard_analytics.py :: export_pnl_excel`**:
  - Imports the existing `calculate_payroll` from `routes.attendance` and invokes it once per calendar month overlapping `[from_date, to_date]`, honouring the DOJ / LWD / attendance rules the admin payroll screen uses (so the excel number matches the on-screen payroll screen exactly).
  - Each month gets its own row in the Fixed Expenses sheet with Category="Payroll", Description="Monthly Payroll - MMM YYYY", Vendor="Fixed Employees", Status="Accrued", and Amount = that month's `summary.total_payroll`.
  - `fixed_exp_total` is topped up with the sum of monthly payrolls, and the Summary sheet's Fixed Expenses + Net P&L lines update automatically.
- **Verified in preview** (admin, 2026-04-01 → 2026-12-31):
  - Fixed Expenses sheet: 7 vendor rows **+ 9 new payroll rows** (Apr→Dec), TOTAL ₹7,06,854.84 (vendor ₹2,52,500 + payroll ₹4,54,354.84).
  - Monthly payrolls scale with headcount: Apr-May ₹80K, Jun ₹52.5K, Jul ₹45K, Aug-Oct ₹15K (single active employee), Nov ₹12.5K, Dec ₹1.39L (second employee joined mid-Nov + partial month), consistent with the admin payroll screen.
  - Summary sheet now shows Fixed Expenses ₹7.07L → **Net P&L ₹−25.70L** (vs ₹−21.16L before payroll was counted).

## Recent (Dec 8, 2026) — LWD'd employees no longer appear in next months' payroll
- **User ask**: if an employee's LWD is set in Fixed Expenses, their name should not appear in next month's payroll list.
- **Backend `backend/routes/attendance.py :: calculate_payroll`**: added an early `continue` that skips an employee whose `lwd` is strictly before the payroll month's `date_from`. Mid-month LWDs still show up with the existing pro-ration (agg_end capped at LWD), so an employee who left on 15-Nov is paid for 15 days of November and then drops out of December's list.
- **Verified in preview**: set LWD = 2026-10-31 on a live test employee (Arjun Namdev, CTC ₹1.8L).
  - `/api/payroll/calculate?date_from=2026-11-01&date_to=2026-11-30` → 6 employees, Arjun **not present** ✓
  - `/api/payroll/calculate?date_from=2026-10-01&date_to=2026-10-31` → 7 employees, Arjun still there with monthly salary ₹15,000 (CTC/12) ✓
  - LWD restored to `None` after verification; no live data left in a modified state.

## Recent (Dec 8, 2026) — P&L Excel export now includes expenses + day-wise view
- **User ask**: the main-dashboard P&L Excel export was missing operating-expense detail. Add (1) Fixed Expenses, (2) Variable Expenses, (3) Labour Cost, (4) Day-wise P&L, (5) Product-wise P&L, (6) Customer-wise P&L — the last two were already present.
- **Backend `backend/routes/dashboard_analytics.py :: export_pnl_excel`**:
  - Fetches `variable_expenses`, `fixed_expenses` and `labour_attendance` (present=True) filtered by `date` ∈ [from_date, to_date] — accrual view so the expense lines up with the P&L period, regardless of when the vendor was paid.
  - **Summary sheet** now ends with an Operating Expenses block (Fixed / Variable / Labour / Total) followed by **Net P&L = Gross Profit − Operating Expenses**.
  - **Day-wise P&L sheet** (new, inserted between Summary and the existing line-level Daily P&L): one row per date with Qty, Sales, COGS, Wastage, Commission, Gross P/L, GM%, Line-item count, plus a TOTAL row that reconciles exactly to the Summary.
  - **Variable Expenses sheet** (new): Date, Category, Description, Paid To, Amount, Payment Status, Payment Mode, Paid By, Paid By Type, Vertical + TOTAL.
  - **Fixed Expenses sheet** (new): Date, Month-Year, Category, Description, Vendor, Amount, Status, Payment Date, Payment Mode + TOTAL.
  - **Labour Cost sheet** (new): per-labour summary (Days Present / Working Hours / OT Hours / Total Cost) with TOTAL row, followed by a full per-day attendance audit trail for drill-down.
- **Frontend** `pages/admin/Dashboard.js :: exportPnlToExcel`: no change needed — hits the same `/api/reports/pnl/export-excel` endpoint.
- **Verified in preview** (admin login, 2026-04-01 → 2026-12-31):
  - File size 2.64 MB (10 sheets). Sheet order: Summary → Day-wise P&L → Daily P&L → Customer P&L → Product P&L → Variable Expenses → Fixed Expenses → Labour Cost → Purchases → Farmer Summary.
  - Summary: Gross Profit ₹10.59L − (Fixed ₹2.52L + Variable ₹16.42L + Labour ₹12.80L) → **Net P&L ₹−21.16L** ✓.
  - Day-wise: 245 date rows + TOTAL (Sales ₹84.56L, Gross ₹16.06L, GM 19.0%, 41,445 line items).
  - Labour: 68 labour summary rows (TOTAL 3,971 days / 35,059 hrs / 732 OT hrs / ₹12.80L) + 3,971 attendance rows for audit — ties exactly to the Summary.
  - Variable: 1,861 rows + TOTAL ₹16,42,538 ✓. Fixed: 7 rows + TOTAL ₹2,52,500 ✓.

## Recent (Dec 4, 2026) — Create Indent photos + admin "Move photos to cloud" button
- **User ask**:
  1. The Create Indent modal in `frontend/src/pages/retailer/Dashboard.js` loads products with `include_images=false`, so `product.image_url` is always empty and no photos show. Load them the same way the Catalogue tab does — call `/api/products/images?ids=` in batches of ≤100 when a category opens and render with `LazyImage` using `catalogueImages[product.id] || product.image_url`.
  2. Add an admin-only "Move product photos to cloud storage" button that first runs a dry run listing every product whose photo is stored in the database or under `/uploads/products/`, then moves them only after confirmation, and lists any product whose photo could not be moved.
  3. Make every new photo upload go to cloud storage only (already true — verified).
- **Frontend `frontend/src/pages/retailer/Dashboard.js`**:
  - New `loadCreateIndentImages(categoryName)` `useCallback`: pulls product IDs from `productsByCategory[categoryName]`, filters out IDs already in `catalogueImages`, and calls `/api/products/images?ids=` in chunks of 100 (the server-side cap), merging the response into shared `catalogueImages` state.
  - `toggleCreateType` now fires the loader when a category opens.
  - New effect watches `showCreateIndentModal`, `expandedCreateTypes`, and `indentSearchQuery`; it auto-loads photos for every pre-expanded (edit-mode) or search-matched category, so both auto-expand paths are covered without the user tapping a chevron.
  - Product rendering now uses `catalogueImages[product.id] || product.image_url` and renders via `<LazyImage>` (same component the Catalogue tab uses), with a clean placeholder when a photo is missing.
- **Frontend `frontend/src/pages/admin/Products.js`**:
  - New admin-only button "Move product photos to cloud storage" (testid `move-photos-to-cloud-btn`), next to Bulk Edit Storage.
  - Dialog has three stages:
    - **Dry run / review**: `GET /api/products/check-images` shows a 5-card summary (cloud / local / database / no photo / to migrate) and a full table of every product in scope with Source badge (Local file / Database) and current URL. "Confirm & move N photo(s)" button; "Cancel" button leaves state untouched.
    - **Migrating**: spinner.
    - **Done**: shows From database / From local files / Already in cloud / File missing / Failed counts, plus a follow-up table with per-product reason for every row that could not reach cloud storage.
- **Backend `backend/routes/products_packaging.py`**:
  - `/products/check-images` now returns the FULL `legacy_upload_url` and `base64_images` lists (previously truncated at 10) plus a new `to_migrate` array and `summary.to_migrate` total for the dialog to render directly. Base64 data-URL blobs are stripped to a `[inline <mime>, ~NN KB]` tag so the payload stays small.
  - `/products/migrate-to-cloud` now also returns `failed_products` (each with id, name, truncated image_url, error) and `cleared_missing_products` (each with id, name, image_url, reason) so the admin dialog can tell the user exactly which products need a manual re-upload.
  - `/products/upload-image` — no change needed; already writes exclusively to Emergent Object Storage. No other photo endpoint in the backend writes to the local filesystem (`LEGACY_UPLOAD_DIR` is read-only during migration).
- **Verified in preview**:
  - Retailer flow: Create Order screen (same products / categories / renderer as the Create Indent modal) expanded across Vegetables, Fruits, Exotic, Sprouts. `/api/products/images` called in 4 batched chunks (1 per category). 32 photos loaded, 0 broken.
  - Admin flow: dry-run showed 22 already-in-cloud, 12 in local /uploads, 58 inline-in-database, 41 no photo, **70 to migrate** (full list visible in the dialog). After confirm → 58 moved from database to cloud, 12 cleared (file missing — follow-up table lists each one with "please re-upload a new photo"), 0 failed. Toast: "Moved 58 photo(s) to cloud storage".
  - Post-migration: `/products/check-images` summary is {cloud: 80, legacy: 0, base64: 0, no_image: 53, to_migrate: 0} — all legacy references are gone.

## Recent (Dec 4, 2026) — Zone sub-groups now bifurcate retailers by the 6 lifecycle buckets
- **User ask**: under User Management → Retailer, each zone's collapsible list previously split only into Active / Churned. Change it to split by the same 6 buckets shown on the top stat cards.
- **Backend**: no changes — reuses the already-existing `GET /api/retailer-lifecycle-map` endpoint which returns `{retailer_id: {bucket, zone, name, is_churned}}` for every retailer using `classify_retailer_lifecycle`.
- **Frontend** (`frontend/src/pages/admin/UserManagement.js`):
  - Added `retailerLifecycleMap` state + `loadRetailerLifecycleMap()` fetched on mount alongside the other loads.
  - Added module-level `LIFECYCLE_BUCKETS` constant with order + colours mirroring the stat cards (Live → emerald, New → sky, Onboarded Not Live → indigo, Dormant → amber, Old Leads → orange, Churned → gray).
  - `retailerZoneGroups` memo now returns `buckets: {live, new, onboarded_not_live, dormant, old_leads, churned}` per zone (and per locality under Unassigned) instead of `{active, churned}`. Falls back to status-based guess when the map hasn't loaded yet so a row is never silently dropped.
  - Replaced `renderStatusBucket` with `renderLifecycleBucket` that loops over `LIFECYCLE_BUCKETS` and renders each sub-group's own icon + colour. Empty buckets are hidden. Sub-group `data-testid` is now `sub-group-zone:<zone>:<bucket>` and `sub-group-loc:<zone>:<locality>:<bucket>`.
- **Verified in preview**:
  - Pune East 1 (Hadapsar) 60 retailers → Live 20 + New 5 + Onboarded Not Live 2 + Dormant 17 + Old Leads 9 + Churned 7 (sum = 60 ✅).
  - Unassigned → Yewalewadi 5 → New 2 + Onboarded Not Live 2 + Old Leads 1 (sum = 5 ✅).

## Recent (Dec 5, 2026) — Customer P&L: silent 10k-row truncation of rejections + daily_cogs (bug)
- **User-reported bug** (production): Customer P&L drill-down for Jai Bhawani Traders Mundhwa showed `-` in the REJECTION column for every date after 2026-10-08; same for Tamanna Mart after 2026-10-04. Raw data existed through Nov 29 for both retailers.
- **Root cause**: `backend/routes/dashboard_analytics.py :: get_pnl_report` fetched retailer rejections with `.to_list(10000)`. Preview DB had **15,814 rejection rows** in a 5-month P&L window; `to_list` returned the first 10,000 in natural (oldest-first) insertion order, so everything past ~Oct 4 silently vanished from `rejection_by_date_retailer` / `customer_pnl.rejection_mrp` / `daily_pnl`.
- **Fix**: `.to_list(10000)` → `.to_list(None)` on the rejections fetch. Testing-agent regression (`backend/tests/test_pnl_rejection_cap.py`, **7/7 passing**) now compares API output to raw Mongo sums and confirms exact equality (JB 55194.0 = 55194.0; TM 75407.0 = 75407.0).
- **Follow-up HIGH finding**: testing agent flagged the **same bug pattern** in the `daily_cogs` fetch (20,420 rows for 5-month range vs 10k cap) — dates after ~Sep 11 fell back to `avg_price_by_product` instead of date-specific COGS. Also applied `.to_list(None)` to the `daily_cogs` fetch and both `daily_stock_status` fetches (closed + historical) that were on the same pattern.
- **Clean-up**: removed two per-row `logging.info` calls inside the ~15.8k-row rejection loop that were spamming the backend log on every wide-range P&L call.
- **Regression**: iter 98 added `test_pnl_cogs_stock_cap.py` (7 tests) and re-ran iter 97's `test_pnl_rejection_cap.py`. **14/14 passing**; 9-15, 10-30, 11-15 line items now match `daily_cogs` for the same (product, date) within 1 paise (625 / 586 / 491 matches, 0 mismatches). All 152 closed daily_stock_status dates visible in daily_pnl. **No production data modified**.

## Recent (Dec 2, 2026) — Deleted invoices no longer inflate P&L / retailer graphs
- **User ask** (produce-hub-384 prod): "Deleted invoices are still counted in the P&L and retailer graphs because their dispatches remain." Fix without touching real data.
- **Flag on delete** (`backend/routes/retailer_portal.py` DELETE /retailer-invoices/{id}): the existing unlink block now also sets `invoice_deleted: true`, `invoice_deleted_at`, `invoice_deleted_from_invoice_id/number` on every dispatch the invoice pointed to. Rows themselves are kept (never delete real data).
- **Clear on re-invoice**: both the regenerate (STEP 10 dispatch sync) and the POST /retailer-invoices claim now `$unset` those four flags so re-linking the dispatch to any new invoice puts it back on P&L.
- **Read-time exclusions** (`backend/dependencies.py`): new helpers `get_deleted_invoice_dispatch_ids`, `apply_deleted_invoice_filter`, `filter_deleted_invoice_dispatches`. Applied to every sales/revenue/graph fetch of `retailer_dispatches`:
  - `dashboard_analytics.get_pnl_report` (customer_pnl, daily_pnl, product_pnl) ✅
  - `dashboard_analytics.calculate_fresh_wastage_for_date` (standalone + pre-fetched path) ✅
  - `dashboard_analytics.get_today_dispatches_stats` ✅
  - `dashboard_analytics` bulk prefetch (`retailer_dispatches_by_date`) and `first_dispatch_pipeline` (VE allocation) ✅
  - `retailer_portal.get_retailer_earnings_summary` (Your Earnings day-by-day chart) ✅
  - `retailer_portal.get_retailer_dispatches` (auto-applies when `current_user.role === 'retailer'`, and via optional `?exclude_deleted_invoice=true` for admin opt-in; admin's operational list stays unchanged by default so re-invoicing flows still work) ✅
  - Covers the legacy case (dispatches without the flag) via `deleted_invoices_audit.dispatch_ids` — existing deleted invoices are already handled without editing data.
- **Admin report + CSV** (user ask): new read-only `GET /retailer-dispatches/no-invoice-report` and `GET /retailer-dispatches/no-invoice-report.csv` endpoints (admin-only, 403 for staff/retailer). Each row: retailer, dispatch date, MRP, net, deleted invoice number (if any), `excluded` (true if flagged OR present in the audit). Frontend button on the Dispatches tab (admin only, `data-testid="open-no-invoice-report-btn"`) opens the modal; CSV download works on the same filters.
- **Tests** (`backend/tests/test_deleted_invoice_pnl.py`, 3/3 passing):
  - `test_delete_lowers_pnl_regen_restores`: seed invoice → baseline P&L includes ₹1000 → delete → P&L drops by ≥ ₹1000 → re-create invoice linking the same dispatch → P&L is restored.
  - `test_no_invoice_report_lists_the_deleted_dispatch`: deleted dispatch appears with `excluded=true` and the correct `deleted_invoice_number`; CSV body contains the expected row + headers; non-admin get 401/403.
  - `test_retailer_dispatches_list_hides_deleted_for_retailer_role`: retailer never sees the deleted-invoice dispatch; admin still sees it by default; `exclude_deleted_invoice=true` lets admin opt in.
- **Full regression** (6 feature test files): 34/34 passing. No production data modified. Nov-29 Tamanna Mart CNs untouched.

## Recent (Dec 1, 2026) — Admin can record rejections for last 90 days (others stay at 30)
- **User ask**: admin should be able to record a rejection against any product supplied in the last **90 days**; field team (and staff) stay at the existing 30-day window.
- **Fix** (`frontend/src/pages/admin/RetailerOrders.js`):
  - `RECORD_REJECTION_WINDOW_DAYS` is now role-gated: `getUser()?.role === 'admin' ? 90 : 30`. Staff on `/admin/retailer-orders` and field_team on their own page therefore keep the 30-day cap.
  - The three UI strings that used to hard-code "30 days" (search placeholder, "Showing products supplied in the last 30 days", empty-state message) now interpolate the actual window.
  - Backend check at `POST /api/retailer-rejections` enforces only qty-vs-supplied on the exact date — it never enforced a 30-day cap — so no backend change is needed.
  - `allDispatchesForRejection` already loads dispatches from `RETAIL_LAUNCH_DATE` to today, so the 90-day look-back has plenty of data to render.
- **Verified on preview**: admin login sees "Search product dispatched to this retailer in last **90 days**…" and the empty-state reads "No products dispatched to this retailer in the last **90 days**." Field team page continues to say 30.

## Recent (Dec 1, 2026) — Indents/Dispatches/Invoices lists default to TODAY (top cards preserved)
- **User ask**: the list under Indent, Dispatch and Invoice tabs should default to today's data only; but the top cards (Today's Orders / Tomorrow's Orders) must keep showing their respective data, not blank.
- **Fix** (`frontend/src/pages/admin/RetailerOrders.js`):
  - `indentDateFrom/To`, `dispatchDateFrom/To`, `invoiceDateFrom/To` defaults changed from `threeDaysAgo..tomorrow` (indents) / `threeDaysAgo..today` (dispatches, invoices) → **`today..today`** across all three.
  - `loadIndents` and `loadDispatches` now **extend the server fetch range outward** to `min(from, threeDaysAgo)` → `max(to, tomorrow)` so the Today's / Tomorrow's Orders top cards (which derive from `indents` + `dispatches` state via `dashboardStats`) always have both today's AND tomorrow's rows available even when the UI filter is today-only.
  - **Client-side filter** added in `setFilteredIndents` / `setFilteredDispatches`: filters loaded state by the user's From/To for the LIST view only. Top cards continue to use the unfiltered `indents`/`dispatches` state (via `filteredIndentsForStats` / `filteredDispatchesForStats`).
- **Verified on preview**: Indents tab shows `From/To 01-Dec 2026`, "Showing 44 indents" (= today only). Top card "Today's Orders (01 Dec)" shows 44 indents / 2030 qty; "Tomorrow's Orders (02 Dec)" shows 0 (actual data — no indents raised for 02-Dec yet). Dispatches and Invoices tabs similarly default to today. Tab-badge counters still reflect the wider fetch (Indents: 89, Dispatches: 46).

## Recent (Nov 30, 2026) — Indent "Modification History" now captures every intermediate edit
- **Bug** (user-reported with screenshot of Tamanna Mart 2026-12-01 indent): the Modification History popup only showed the first step (Created) and the latest step (Modified), dropping intermediate edits. For the reported indent (admin auto-created → retailer edited → admin edited) only 2 of 3 entries rendered.
- **Root cause**: `PUT /api/retailer-indents/{id}` in `backend/routes/retailer_portal.py` (used by both admin and retailer frontends) stamped `last_modified_at/by_*` and wrote an audit snapshot to `indent_revisions`, but **did not** append to the indent's own `revision_history` array. The frontend popup walks exactly this array (lines 26521-26557 in `RetailerOrders.js`), so only the latest edit was visible via the `last_modified_*` fallback and intermediate edits silently vanished.
- **Fix** (3 changes):
  1. `retailer_portal.py` PUT endpoint now appends a `{revised_at, revised_by, revised_by_role, revised_by_name, previous_item_count, new_item_count, previous_total_qty, new_total_qty, reason: "put_endpoint_edit"}` entry on every call, mirroring the retailer-resubmit path already in place.
  2. Auto-indent generators (`forecasting/service.py` v2 and `forecasting/legacy_v1.py` v1) now stamp `created_by_role: "admin"` and `created_by_name: "Auto-generated"` so the Created event reads "Created by Admin (Auto-generated)" instead of "Created by Unknown (Auto-generated)".
  3. Frontend popup falls back to `role=admin` + `name=Auto-generated` when `is_auto_generated=true` and the stored doc has no explicit creator, so legacy pre-fix indents also render cleanly.
- **Test coverage**: `backend/tests/test_indent_modification_history.py` locks in the 3-step scenario:
  - admin auto-creates indent → retailer PUT → admin PUT ⇒ `revision_history` has exactly 2 entries in the right roles and order, with correct previous/new item counts and total qty.
  - single admin PUT ⇒ exactly 1 revision entry, role=admin.
- **Regression**: 37 of our indent-related tests pass; 3 pre-existing `test_indent_upsert_dedup.py` failures are unrelated (data collisions with real preview indents on TEST_DATE_A, present on `main` before this change).
- Pre-fix indents whose revisions were lost are unrecoverable — the write path never stored them. Going forward every edit is captured.

## Recent (Nov 30, 2026) — Admin: Download Retailers (Excel) in User Management
- **New admin-only button** "Download Retailers (Excel)" in `/admin/users` top-right (`data-testid="download-retailers-excel-btn"`, hidden for non-admins). Hits `GET /api/users/retailers/export` with a 120-second timeout.
- **Backend endpoint** (`backend/routes/users.py`): admin-only export that streams a `Retailers_YYYY-MM-DD.xlsx` (openpyxl) with 11 columns exactly as the user asked — S. No, Retailer Name (Shop), Owner Name, Locality, Zone, Status, Onboarding Date, Address, Phone, Num of Orders, First Payment Status. Non-admin gets 403.
- **Column semantics**: `Num of Orders` = `retailer_invoices.count_documents({retailer_id})` via a single `$group` pass; `First Payment Status` = "Yes"/"No" based on whether any `retailer_payments` row exists for that retailer (user's definition — "if even 1 payment has been made by the retailer against any invoice"). `Locality` maps to `area` (the field actually used in retailer docs). Rows are sorted newest-onboarding-first.
- **Verified on preview**: 149 retailer rows exported (20 KB xlsx), e.g. Poornima SM shows 5 orders / First Payment=Yes; brand-new retailers show 0 / No. Admin gets 200, retailer login gets 403.

## Recent (Nov 30, 2026) — Excess-payment credit notes completed + verified (iter 95-96)
- **Shared helper is now the single source of truth**: `_compute_invoice_excess(invoice, retailer)` in `backend/routes/retailer_portal.py` computes `excess = paid − (effective_net_payable − credit_adjusted)`. Payment (`record_invoice_payment`), bulk payment (`create_bulk_retailer_payment`), invoice regenerate (STEP 9b), backfill GET (`list_excess_backfill_candidates`) and backfill POST (`run_excess_backfill`) all go through this same helper so each invoice has AT MOST one excess CN and 100%-upfront retailers follow the invoice-screen payable.
- **Two correctness bugs fixed** (flagged by testing iter 95):
  (a) **credit-twice**: old formula `paid + credit − final_payable` double-counted the credit since `final_payable = net_payable − credit`. Fixed to `paid − payable` where payable already has credit netted out. Impact: a ₹100 invoice settled by ₹40 CN + ₹60 cash no longer raises a spurious ₹40 'Excess Payment' CN; the live preview backfill list went from 6 false-positive Puneri Fresh Mart rows to 0.
  (b) **upfront payable**: payment/bulk/backfill used stored `net_payable` instead of `_get_effective_net_payable`. Fixed so an upfront collection that exactly matches the invoice screen never creates an excess CN. The bulk allocator's cap and the helper's compare now agree.
- **Retailer portal 403 fixed**: `GET /api/retailer-credit-notes/summary/{retailer_id}` now returns 200 when the caller is the retailer whose id matches the path (403 for a different id, still 200 for admin/staff/field_team). The retailer Dashboard's Credit Notes block loads without 403s.
- **Admin screen 'Excess Payment Credit Notes'** (NEW, `frontend/src/pages/admin/RetailerOrders.js`): purple button `data-testid="open-excess-cn-modal-btn"` on the Credit Notes toolbar next to the unchanged 'Backfill Missing CNs'. Opens a modal `data-testid="excess-cn-modal"` with a 'Since (invoice date)' picker default 2026-11-17, a table showing Invoice # · Date · Retailer · Upfront % · Final Payable · Paid · Excess, 100%-upfront rows highlighted amber and **unticked by default**, a Select-All header checkbox, and a `Create Credit Notes for Selected (N)` submit (120-second request timeout). Results panel shows every created CN number. Uses existing `GET/POST /api/retailer-credit-notes/excess-backfill`; no overlap with the 'Backfill CN' button.
- **Invoice-date filter added to Admin Credit Notes list**: `GET /api/retailer-credit-notes` now accepts `invoice_date_from` / `invoice_date_to` in addition to the existing `start_date` / `end_date` (recorded date). Frontend toolbar surfaces both ranges with testids `cn-recorded-date-from/to` and `cn-invoice-date-from/to`; Clear button `cn-filters-clear-btn` resets all four plus the retailer filter.
- **Backfill POST remarks + status**: CN remarks is now just `Excess Payment` (no "(backfill)" suffix); the response returns `status: "updated"` when the helper updated an existing excess CN and `"created"` on first write.
- **Pre-existing CN-number collision bug mitigated**: `get_next_credit_note_number` now seeds the per-prefix counter against `max(existing CN-<prefix>-NNNN seq)` on first use (via `_seed_cn_counter_from_existing`, idempotent per process, race-safe via `$max`). Impact: BAG counter went from 6 → 1258 on first excess CN for Bagwan; next CN is CN-BAG-1259, not the previously-colliding CN-BAG-0007.
- **No production data modified**. The Nov-29 Tamanna Mart backfilled CNs were not touched. Test retailers/invoices/payments were seeded as `TEST-RET-*` / `TEST-INV-*` and cleaned up by id.
- **Regression**: 29 backend tests pass (9 in `test_excess_payment_credit_note.py`, 5 in `test_backfill_cn_skip_and_void.py`, 9 in `test_excess_cn_upfront_bulk_edge.py`, 6 in `test_excess_cn_iter96_fixes.py`). Frontend admin modal + invoice-date filter + Clear + retailer portal CN visibility all verified by testing agent.

## Recent (Nov 28, 2026) — Field Team modal: segregate by "next-day indent" + Created By, drop Upfront/Comm
- **Backend (`backend/routes/users.py`)**: `GET /api/retailers-by-category/{category}` now attaches `next_order_date` and `next_order_created_by` to **every** bucket's rows (previously only `new`). Same bulk indent + creator lookup; one extra `retailer_indents` query capped by `retailer_ids`.
- **Frontend (`frontend/src/pages/field_team/Dashboard.js`)**: clicking any Live / New / Onboarded-Not-Live / Dormant / Churned card now fetches the enriched list for that bucket. The modal body:
  (a) splits retailers into a green **"With indent for tomorrow (N)"** section and an amber **"Without indent for tomorrow (N)"** section using IST tomorrow;
  (b) shows **"Created By: <name>"** under each shop that has a tomorrow indent (admin / field team / retailer / auto — resolved on the server by `created_by_role` + user lookup);
  (c) drops the "100% Upfront · 20% Comm." line from every row.
- Validated live: posted a tomorrow indent for Jai Bhawani Traders (one of Ayaz's dormant shops) → modal showed `WITH INDENT FOR TOMORROW (1) · Jai Bhawani Traders Mundhwa · Created By: Admin User · ₹36,108` above `WITHOUT INDENT FOR TOMORROW (53)`. Indent deleted after screenshot.

## Recent (Nov 28, 2026) — Old Leads block portal login + mandatory churn remark
- **Old Leads auto-flip + login block**: `/api/retailer-stats` now auto-marks every retailer currently in the `old_leads` bucket as `status: "old_leads"` (once, guarded by `auto_old_leads_marked`). `classify_retailer_lifecycle` short-circuits on that status so counts stay stable. `POST /api/auth/login` blocks retailer accounts with `status == "old_leads"` returning the exact message `"Account Blocked. Contact Vezlo team at below details:\nemail: vezlofreshtech@gmail.com\nnumber: 9987919966"`.
- **Admin reactivation**: status dropdown now has Active / Old Leads / Churned. Changing an Old Leads retailer back to Active clears the auto flag's effect (`old_leads_reactivated_at` recorded) — subsequent `/api/retailer-stats` calls honour the admin's decision and never re-flip.
- **Mandatory churn remark**: `UserUpdate` carries `churn_remark`. `PUT /api/users/{id}` with status → `churned` now:
  (a) **hard-blocks** on any pending payment with the exact message `"Payment is pending. Can't mark as churn"`;
  (b) **requires** a non-blank `churn_remark`, otherwise returns `"Please add a remark before marking the retailer as churned."`;
  (c) appends the remark to a `churn_history` audit list with timestamp, admin id and admin name.
- **UI** (`UserManagement.js`): status badge shows `Old Leads` in orange; edit modal exposes the new status option with a hint, and a mandatory multi-line Churn remark textarea appears the moment Churned is selected, with client-side validation that matches the backend.
- **Validated end-to-end** on preview: login block returns the exact message, reactivation lifts the block, stats-refresh no longer re-flips, churn without remark returns the correct 400, churn with remark succeeds.

## Recent (Nov 28, 2026) — Product-wise P&L: kg-based rejection % + unified display formatters
- **Helper `frontend/src/utils/productPnl.js`** gets two new exports — `formatInt(n) = Math.round(n || 0).toLocaleString('en-IN')` and `formatPct(n) = (n || 0).toFixed(1)`. Every currency / qty / kg value (including Avg ₹/kg and profit per unit) in the Product-wise P&L tab, its category / sub-group / product rows, its footer and the date-wise popup (day rows, customer sub-rows, totals) now goes through these. Rounding happens only at display time; all calculations stay at full precision.
- **`buildRejectionMaps`** now also accumulates `qty_kg` using `resolveVariantWeight(variant_name, variant_id, { packagingsById })` with `qc_packaging` weights. When weight can't be resolved, quantity is treated as kg. Both the row and popup load packagings from `/api/qc-packaging` and feed them in.
- **Rejection %** is now `rejection_kg / supplied_kg × 100` at every level (product row, popup day row, popup customer sub-rows, popup totals). Rejection AMOUNT is unchanged. Days sum to the row exactly by construction.
- **Tests**: `frontend/src/utils/productPnl.test.js` grew from 17 → **22 tests, all green**. Added fixtures guarantee `formatInt(1234.567)` → `"1,235"`, Indian grouping for `1,23,456`, and the Onion scenario (528 × 1000 g + 353 × 500 g + 24 × 500 g supplied, 10 × 1000 g + 9 × 500 g rejected) hits **rejection % ≈ 2.02** with rejection amount unchanged.
- No backend, API, or database changes.

## Recent (Nov 27, 2026) — Retailer Orders page: same 7-card lifecycle bar + movers modal
- Retailer Orders admin page (`frontend/src/pages/admin/RetailerOrders.js`) now uses the same compact **7-card** lifecycle bar introduced on User Management ▸ Retailers: Live · New · Onboarded Not Live · Dormant · Old Leads · Churned · Total. `lg:grid-cols-7`, fits one row at 1440px without horizontal scroll.
- Each card is still clickable → opens the existing full zone-grouped category drilldown (`openCategoryModal`). Backend already supports `old_leads` as a valid category.
- **Dormant** and **Old Leads** each show the same `Moved in 7d · 15d` sub-links wired to `GET /api/retailers-recent-transitions`. The modal on this page is identical to the one on User Management.
- `RetailerStatCard` and `RetailerMovedLinks` are pulled out to **module scope** so React doesn't unmount / remount the button components on every parent re-render (the parent re-renders a lot while the Rejection Loss block fetches).
- The "Pending to go live" secondary chip is now `onboarded_not_live + old_leads` so it still means "every active retailer with zero deliveries ever" after the split.

## Recent (Nov 27, 2026) — Retailer lifecycle: 7-card compact bar + Dormant / Old Leads movers modal
- **New bucket `old_leads`** added to `RETAILER_LIFECYCLE_CATEGORIES` in `backend/utils/retailers.py`. `classify_retailer_lifecycle` now splits the zero-delivery branch by onboarding age: ≤15 days → `onboarded_not_live`, >15 days → `old_leads`.
- `GET /api/retailer-stats` returns all 7 counts. Field-team portfolio also returns `old_leads`.
- **New endpoint `GET /api/retailers-recent-transitions?bucket=dormant|old_leads&days=7|15`** returns retailers that moved into the bucket within the given window. Transition date = `last_invoice + 15d` for dormant, `created_at + 15d` for old_leads. Payload includes shop, owner, mobile, zone, locality, assigned field-rep and the exact transition date.
- **Frontend `UserManagement.js`**: the old 4 cards are replaced by **7 compact cards** in order Live → New → Onboarded Not Live → Dormant → Old Leads → Churned → Total. `lg:grid-cols-7` keeps them in a single row at desktop widths (verified at 1440px — no horizontal scroll). Each card has an icon + tiny HelpCircle tooltip explaining the rule.
- **Dormant and Old Leads** cards expose `Moved in 7d · 15d` sub-links that open a shared modal with a date-sorted table and 7/15 window toggle.

## Recent (Nov 27, 2026) — User Management ▸ Retailer tab: nested zone / status groups + wider search
- **Everything collapses by default**: every zone starts closed, so the admin first sees just the zone headers (colour-coded from the shared zone palette) with retailer counts.
- **Active / Churned sub-groups per zone**: clicking a zone reveals an "Active" bucket (light green) and a "Churned" bucket (grey), each with its own expand chevron and count. Serial numbers reset inside each bucket.
- **Unassigned → Locality → Active / Churned**: the Unassigned zone adds an intermediate level. Retailers are first grouped by their `area` (locality) in alphabetical order (with "No locality" last), and each locality then splits into Active / Churned.
- **Search broadens to 4 fields**: shop name (`company_name`), owner name (`name`), mobile (`contact`) and locality (`area`). Placeholder updates on the Retailer tab. Any non-empty search auto-expands every matching group so results stay visible.
- Implementation: a single `expandedKeys` map holds the expansion state for zone / status-bucket / locality / locality-status levels using keys like `zone:<zone>:active` and `loc:Unassigned:<loc>:churned`. No backend or data-model changes.

## Recent (Nov 27, 2026) — Product-wise P&L: real commission per line, popup ≡ row parity
- **Shared helper `frontend/src/utils/productPnl.js`**: `buildAliasResolver`, `buildRejectionMaps`, `convertRejectionToPurchase`, `sumLineItems`, `computeProductMetrics`. The per-product row (`loadProductPnlData` + computeProductsPnl `useEffect`) AND the date-wise popup (`loadProductDetail`) now both go through these helpers, so the daily rows in the popup add up to the row they were opened from.
- **Flat 20 % removed everywhere in the popup**: `loadProductDetail`, the per-customer sub-rows and the totals row no longer multiply `sales × 0.20` or print a hard-coded `(20 %)` label. Commission per day = sum of each line item's `item.commission`; commission % = commission / sales. Honours mixed retailer rates (15 % / 20 % / 0 %).
- **Rejection aligned with the row**: `buildRejectionMaps` keys rejection by the alias-target product name (previously a child product's rejection never reached the aggregated row), and the popup now reuses the row's aggregate purchase/selling price ratio to convert each day's MRP rejection — days sum to the row within ₹0.01.
- **Tests**: `frontend/src/utils/productPnl.test.js` — 17 Jest tests. Covers alias resolution, rejection alias roll-up, Retail-vs-QC branching, and the two invariants the user asked for: popup daily commission ≡ row commission with mixed 15/20/0 % items, and Σ daily gross P&L = row gross P&L within ₹0.01.
- **No backend changes.** No touch to Customer-wise P&L or any other P&L screen. React compile: pass (only pre-existing hooks warnings).

## Recent (Feb 2026) — Stock Status: zero-dispatch confirm, opening fallback, next-day cascade, backfill
- **Zero-dispatch close is now a confirm, not a block**: `POST /stock-status/close` still returns a 400 with `detail.warning='zero_dispatches'` when total dispatch qty is 0, but the frontend (`StockStatus.js`) now prompts with `window.confirm` and retries the same payload with `force_close: true`. On success the response also echoes `zero_dispatch_warning` so an audit trail can be surfaced.
- **Shared opening resolver**: `resolve_opening_stock(product_id, for_date)` returns `(closing_qty, avg_price)` from the MOST RECENT earlier closed record (not only yesterday). Carries the earlier record's `avg_price` into the new row's `opening_price`. Applied in `get_today_stock_status`, the "create-new-record" branch of `close_stock_status`, and the two procurement sync paths (`procurement.py` + `procurement_new.py`). The "products requiring closing" list intentionally still uses the yesterday-only lookup so backfilled history doesn't force every product to be closed on every day.
- **Next-day cascade on close**: After each entry is closed, `recompute_next_day_wastage_after_close` rewrites the next day's `opening_qty` and — if the next day is already closed — recomputes its wastage with the same formula the row-edit cascade uses. Non-fatal.
- **Admin-only backfill endpoint**: `POST /api/stock-status/backfill-openings?start_date=...&end_date=...&dry_run=true` walks every day in the range and plans an opening rewrite for any record whose `opening_qty` is behind the most recent earlier close. Closed days get their wastage re-computed with the new opening; `closing_qty` is never overwritten. `dry_run=True` by default returns the full plan without writing; `dry_run=False` writes and cascades. Max range: 2 years.
- **Tests**: `backend/tests/test_stock_status.py` (4 tests, all pass) covers zero-dispatch warn+force_close, the gap-day opening fallback, the next-day wastage cascade, and the backfill dry-run+live-run. Full regression: 21/21 pass across the four task test files.

## Recent (Feb 2026) — Bulk Invoice plan-line scoping + indent/plan sync (Task C)
- **`unresolved_products` check narrowed**: Bulk Invoice's "Please enter quantity in Dispatch Planning or tick Not available" guard now only inspects plan docs whose `product_id` appears with qty > 0 in an active indent for the retailers in the request. A plan record at 0 qty for a product no retailer has on an indent today no longer blocks the bulk run. A product that IS on an indent but has 0 planned qty still blocks (the staff must resolve or tick Not available).
- **Per-retailer plan loop**: inside the bulk loop, plan entries whose `product_id` isn't on the current retailer's active indent are skipped so stale plan lines never leak into a dispatch.
- **Indent edit/delete syncs `dispatch_plans`**: new `_sync_plan_lines_to_indent` runs after `update_retailer_indent` (for both old and new retailer when the retailer changes) and after `delete_retailer_indent`. Drops retailer entries whose (product, variant) isn't on the retailer's active indent any more. Order of operations was tightened so the plan-reassignment on retailer change happens FIRST, then the sync pass.
- **Dispatch Planning save orphan cleanup**: `_cleanup_orphan_plan_retailers` pass runs after every `POST /api/dispatch-plans/save`, removing retailer entries whose (retailer, product, variant) has no matching active indent on that date.
- **One-invoice-per-retailer-per-date preserved**: in the bulk loop, if a retailer already has an invoice for the dispatch date, the new dispatch's items are APPENDED to that invoice (`_append_dispatch_to_invoice`, extends `dispatch_ids`, merges items, recomputes gross/commission/net via the retailer's current commission %) instead of creating a second invoice. `invoice_date` is matched by `^YYYY-MM-DD` regex because stored as full ISO timestamp.
- **Tests**: `backend/tests/test_bulk_invoice_plan_scoping.py` (6 tests, all pass) covers the two bulk-block scenarios, edit-sync, delete-sync, save orphan cleanup, and the one-invoice append rule. Full suite: 17/17 pass across all three task test files.

## Recent (Feb 2026) — Safe indent create/edit (Task B)
- **Frontend reset of editing state**: `resetIndentForm` now also clears `editingIndent` and the `existingIndentWarning`. The `New Indent` button, Cancel, and the X closer all re-run this reset so the next open always creates a FRESH record. Fixes a bug where editing then re-opening the modal could send a PUT-style payload for a new indent.
- **Backend 409 warning instead of silent upsert**: `POST /api/retailer-indents` and the field-team equivalent (`routes/field_team.py`) no longer replace an existing indent's items when the same (retailer, date) already has one. They return `409` with `detail={code:'existing_indents_warning', message, existing_indents:[...]}`. The retailer self-resubmit path keeps the legacy upsert so the mobile portal flow is unchanged.
- **Three resolutions**: The client retries with `conflict_resolution` = `"separate"` (insert alongside), `"append"` (extend items on the first existing indent) or nothing (cancel). Model field added to `RetailerIndentCreate`.
- **Multiple indents badge**: Indent list row shows a rose `Multiple indents (N)` chip when a `(retailer, indent_date)` pair has >1 record. Count built via `useMemo` on `indents`.
- **Revision history**: New `indent_revisions` collection. Snapshots previous items every time items are replaced (update endpoint, retailer resubmit, field-team upsert, append). `_save_indent_revision` helper, non-fatal on failure.
- **Bulk Invoice**: Per-indent dispatch guard replaced the per-(retailer, date) invoice guard so a second same-day indent still gets dispatched + invoiced.
- **Tests**: `backend/tests/test_safe_indent_create.py` (5 tests, all pass) covers warning dialog, separate/append flows, revision snapshot, and bulk-invoice-for-both.

## Recent (Feb 2026) — Admin dispatch modal: uninvoiced plan picker & per-variant cap (Task A)
- **`+ Add uninvoiced item`**: new button inside the dispatch modal opens a picker (`showUninvoicedPlanPicker`) listing every `dispatch_plans` line with remaining qty for the dispatch date, across ALL retailers. Each pick adds a row to the dispatch form carrying `from_plan_line=true` + `source_plan_retailer_id` so the backend knows it's a plan-borrow line. Lines already added are filtered out when the picker re-opens.
- **`+ Add any variant`**: adds a blank row. The Product cell renders an inline product search dropdown (`dispatchProductSearch` / `dispatchProductOpenIndex` state) when `product_id` is empty. Submit rejects rows that still have no product picked.
- **Backend endpoint**: new `GET /api/dispatch-plans/uninvoiced-for-date?date=YYYY-MM-DD` in `routes/dispatch_planning.py` returns `{lines: [{product_id, product_name, variant_id, variant_name, mrp, planned_qty, dispatched_qty, remaining_qty, source_retailer_id, source_retailer_name}]}`. Supplied qty counts BOTH direct retailer supply AND plan-line rows on other retailers' dispatches (de-duplicated via `source_plan_retailer_id`).
- **Follow-up dispatch cap** is now per `(product_id, variant_id)` not just product. `_order_remaining_by_product_variant` builds the new map; `_enforce_followup_dispatch_limits` splits incoming items into `plan_items` (go through `_enforce_plan_line_caps`) and `normal_items` (go through the strict per-variant indent cap).
- **Plan-line reassignment**: After a successful dispatch create, `_reassign_plan_lines_to_receiving_retailer` moves the matching `dispatch_plans.retailers` entry from the source retailer to the receiving retailer. Non-fatal — a reassignment failure never rolls back the dispatch.
- **Indent retailer change**: `_reassign_plan_lines_on_retailer_change` walks every `dispatch_plans` doc on the indent date and migrates every entry owned by the old retailer to the new retailer.
- **Models**: `RetailerDispatchItem` gained `from_plan_line`, `source_plan_retailer_id`, `source_plan_variant_id`, `source_plan_variant_name`.
- **Tests**: `backend/tests/test_followup_dispatch_per_variant.py` (6 tests, all pass) covers per-variant cap, plan-line bypass, plan-line cap, plan-line move, indent retailer change move, and the new endpoint.
- **Frontend E2E** (testing agent iteration 94): 8 flows verified. Three minor follow-ups actioned (product picker on blank row, disabled state on warning dialog, picker re-open filter).

## Recent (Feb 2026) — Retailer modal: delivery-route hints
Two new optional fields on the retailer create/edit modal, used by the route-plan builder for day-of delivery ordering (sequence num wins; fallback to the "after" hint).
- **Delivery Route Sequence Num** — integer 1-100, blank by default. Sending `0` or empty clears it on update.
- **Delivery After Retailer** — searchable dropdown of all retailers (self excluded, labelled `{name} — {zone}`). Blank by default. Self-reference is rejected (400).
- **Backend** (`backend/models.py`, `backend/routes/users.py`): added `delivery_sequence_num` + `delivery_after_retailer_id` to `User` / `RegisterRequest` / `UserUpdate`; validated inside `create_user` and `update_user` (1-100 or clear-with-0, peer must exist and must be a retailer, no self-ref). Verified via curl round-trip: set → read back, out-of-range → 400, 0 → cleared, self-ref → 400.
- **Frontend** (`pages/admin/UserManagement.js`): both inputs live in the retailer-only section right after Zone/Lat/Lng; prefilled on edit, submission cleans blanks, cross-field validation runs client-side before POST/PUT.

## Recent (Feb 2026) — User Management: Zones tab + grouped Retailers
1. **Serial numbers** on User Management → Retailers table (and on every role tab). Per-zone S No inside the Retailers tab (1-N inside each zone group); flat 1-N on the other tabs.
2. **Zone grouping on Retailers tab** (`pages/admin/UserManagement.js`): retailers are now clubbed by their `zone` field under emerald-green collapsible headers showing retailer count. Unassigned retailers appear in an "Unassigned" bucket last.
3. **New Zones tab** next to Field Team (`pages/admin/ZonesPanel.js`): two-column layout.
   - **Left: Zones** — list with locality + retailer counts, chevron to expand (shows locality chips), per-row Edit + Delete. Zone modal takes a name + a multi-select of master localities with "Current" / "In: {other zone}" badges to warn about moves (one-zone-per-locality rule).
   - **Right: Master Localities** — inline add, search, per-row Delete, zone-assignment chip (or amber "Unassigned").
4. **Backend** (new `backend/routes/zones.py`, wired via `routes/__init__.py` + `server.py`):
   - `GET /api/zones`, `POST /api/zones`, `PUT /api/zones/{id}`, `DELETE /api/zones/{id}`
   - `GET /api/master-localities`, `POST /api/master-localities`, `DELETE /api/master-localities/{id}`
   - Collections: `zones` (`{id, name, created_at, updated_at}`), `master_localities` (`{id, name, zone_id?, created_at}`).
   - **Auto-seeding**: On first `GET /api/zones` or `/api/master-localities` when the collection is empty, the endpoint pulls distinct non-empty `area`/`zone` strings from existing retailers and bootstraps 12 zones + 57 localities (verified on preview).
   - **Retailer auto-sync**: Every zone save/rename/delete, and every master-locality delete, patches the `zone` field on every retailer whose `area` matches so the Retailers tab grouping stays in sync automatically.
   - **One-zone-per-locality rule**: Enforced inside `_reassign_localities` — ticking a locality already owned by zone A and saving under zone B silently moves it (with the Heads-up banner in the modal).
   - Admin/staff gated via `_require_admin_or_staff`. Hard deletes only via explicit admin action, narrowly filtered by UUID (same pattern as `delete_credit_note`).
5. **Verified** on preview: Retailers tab shows S No + zone groups; Zones tab shows 12 bootstrapped zones + 57 localities; create/rename/delete zone round-trip returns `{deleted: true, retailers_cleared, localities_freed}` as expected.

## Recent (Feb 2026) — Rejection Loss modal: bucket + zone grouping
- **User ask**: In the admin "Rejection Loss Details" popup (click "View Details" on the Rejection Loss card), club retailers by **bucket** (Live / New / Dormant / Onboarded (not live) / Churned) and inside each bucket further club by **zone**, so the user can expand/collapse at each level.
- **Backend** (`backend/routes/users.py`): new `GET /api/retailer-lifecycle-map` returns `{retailer_id → {bucket, zone, name, is_churned}}` for every retailer. One query, admin/staff only, fetched once per modal open. Classifies via the shared `classify_retailer_lifecycle` helper (live / new / dormant / onboarded_not_live / churned).
- **Frontend** (`pages/admin/RetailerOrders.js`):
  - New state `retailerLifecycleMap`, `rejLossBucketCollapsed`, `rejLossZoneCollapsed`.
  - New `rejLossGroupedRows` memo that takes the existing `rejLossRetailerRows` (same per-retailer aggregates as before), applies the search + Except-Churned filters, then shapes them into `[{bucket, label, count, zones:[{zone, count, retailers:[…], …aggregates}], …aggregates}]` with buckets ordered Live → New → Dormant → Onboarded → Churned, zones sorted alphabetically (Unassigned last), retailers sorted by rejection % desc.
  - New L1 table renders two collapsible header rows (bucket + zone) with aggregate Rejected Qty / Supplied Qty / Rejection % / Rejection Value, then the original retailer rows indented under. Each header has `data-testid="rejloss-bucket-row-{bucket}"` / `rejloss-zone-row-{bucket}::{zone}`; retailer rows have `rejloss-retailer-row-{retailer_id}`.
  - Fallbacks: single-retailer shortcut mode or lifecycle map not yet loaded → previous flat list.
- **Verified** on preview: Live has 29 retailers · 4 zones · 20.9% rejection, Dormant has 46 retailers · 5 zones · 27.5% rejection. Collapsing a bucket hides its zones + retailer rows; expanding the zone header shows the retailer rows below it.

## Recent (Feb 2026) — Credit Note cleanup (5 asks)
1. **ISO created_at everywhere** (`backend/routes/retailer_portal.py`): POST `/retailer-credit-notes` and POST `/retailer-credit-notes/from-excess` now save `created_at`, `updated_at`, and `rejection_date` as `datetime.now(timezone.utc).isoformat()` strings — matching every other write path. One-time startup migration in `backend/server.py` scans `retailer_credit_notes` for `{$type:"date"}` values on `created_at`/`updated_at`/`rejection_date` and coerces them to ISO strings (UTC-aware, idempotent, logs only when it actually coerces). Verified: 2 BSON Date values converted on first run; subsequent runs log nothing.
2. **Removed manual 'CN' button on excess-paid invoices** and tightened `/from-excess` backend guard: now blocks with HTTP 409 when the invoice already has ANY CN with `source in {'excess_payment','overpayment_on_regeneration'}` (previously only duplicated amounts were blocked). Admin excess-paid invoice rows now show only 'View'. The duplicate-CN alert dialog in the admin UI was removed with the button.
3. **Auto overpayment CN on invoice regeneration** (in the regeneration flow of `retailer_portal.py`): the auto-created CN now sets `remarks='Excess Payment'` and the parent invoice is updated with `has_excess_credit_note=True`, `excess_credit_note_id`, `excess_credit_note_amount`. The admin UI (Payment Details pending list, invoice-row adjustments chip + detail, invoice-originated CNs list, Payment History modal) and the retailer portal (Statement block + CN table row) now show `'Excess Payment'` for both `excess_payment` and `overpayment_on_regeneration`.
4. **Row-level Delete action on Credit Notes list**: new red "Delete" button in an `Actions` column on the admin Credit Notes expanded table (`data-testid=cn-delete-btn-{id}`). Enabled only when `status==='pending' && adjusted_amount===0`; disabled with an explanatory tooltip otherwise. Backend DELETE now (a) also rejects when `adjusted_amount>0`, (b) for excess/overpayment CNs clears `has_excess_credit_note` + unsets `excess_credit_note_id`/`excess_credit_note_amount` on the invoice, (c) for rejection CNs clears `has_credit_note`/`credit_note_amount`.
5. **Removed 'Cleanup Bogus CNs'** button + endpoint. The POST `/retailer-credit-notes/cleanup-bogus-reconciliation` route is deleted from `retailer_portal.py`; the admin button and its handler + state (`isCleaningBogusCNs`, `cleanupBogusCreditNotes`) are deleted from `RetailerOrders.js`.

**Verified**: 14/14 backend pytest + 100% frontend (4/4 label spots + 3 smoke checks) via testing agent across iterations 92-93.

## Recent (Feb 2026) — Invoices tab: per-zone Bulk Print
- **User ask**: Mirror the Indents-tab "Bulk Invoice" button on every Invoice zone header, centered. Clicking it pops a modal listing all retailers whose invoices are under that zone/date (all checkboxes pre-ticked). Hitting Print pushes every selected invoice into the browser's print queue in one shot (Hindi + English in brackets).
- **UI** (`pages/admin/RetailerOrders.js`, zone-header around line 16183): added a **sky-blue "Bulk Print" button** absolutely centered (`absolute top-1/2 left-1/2 -translate-x-1/2 -translate-y-1/2`) on every Invoices zone header, with the left-stats row reserving `pr-36` padding so the stats and button never collide. `data-testid="bulk-print-inv-btn-{zoneKey}"`.
- **Modal** (`data-testid="bulk-print-inv-modal"`):
  - Title: `Bulk Print — {zone} (date)`
  - Table: Retailer · Invoice # · Items · Net Payable, one row per invoice under that zone/date.
  - Row click or per-row checkbox toggles selection. Header checkbox is a Select-All toggle (all pre-ticked on open).
  - Footer counter "N selected / M total" + Cancel + "Print N invoice(s)" primary button.
- **Print flow** (`submitBulkPrintInvoices`): pre-opens the print popup SYNCHRONOUSLY from the click (same prod-popup-blocker rule as the Bulk-Invoice auto-print), paints a "Preparing invoices…" spinner, fetches each `/api/retailer-invoices/{id}` in parallel, then hands the stack to the shared `printInvoicesBulk(invoices, 'hi', existingWin)`. The child window's inline script auto-fires `window.print()` on load.
- **Verified** on preview (03 Nov 2026 · Pune East 1, 13 invoices):
  - Modal row count: 13 ✓
  - Default selected: 13/13 ✓
  - Submit label: "Print 13 invoices" ✓
  - Select-All toggle: 13 → 0 → 13 ✓
  - Zone header shows Bulk Print on every zone across the Invoices tab.

## Recent (Feb 2026) — Bulk Invoice auto-print popup blocked in production
- **Bug** (reported from production, Feb 2026): Clicking "Dispatch & Invoice" in the Bulk Invoice modal created the invoices on the backend but no print dialog opened afterwards. Nothing reached the printer.
- **Root cause** (`pages/admin/RetailerOrders.js::submitBulkInvoice` / `printInvoicesBulk`): `window.open('', '_blank')` was called **after** `await api.post(...)` — i.e. in a later microtask, no longer inside the user-gesture callstack. Chrome/Safari/Edge in production block that popup silently (worked in preview only because popup blockers are lax over HTTP localhost).
- **Fix**:
  1. In `submitBulkInvoice`, open the popup **synchronously** at the very start of the click handler (before `await`), paint a "Generating invoices…" spinner placeholder in it, then keep the handle for later.
  2. After the bulk API call returns and the per-invoice details are fetched, reuse the same handle to rewrite the window with the full invoices HTML.
  3. Moved the `window.print()` trigger from a parent-side `setTimeout` to an inline `<script>` inside the child window that listens on `load` and prints 500ms after layout. This survives fonts being slow and parent navigation.
  4. `printInvoicesBulk(invoices, lang, existingWin=null)` now accepts an optional pre-opened window; falls back to `window.open` for other callers.
  5. Error paths close the placeholder window; no successful invoices → close it; popup blocked → toast "Please allow popups to auto-print bulk invoices."
- **Verified**: Frontend compiled cleanly (only pre-existing eslint warnings). User to confirm the print dialog opens automatically after the next bulk run in production.

## Recent (Feb 2026) — User Management: Commission/Upfront fields couldn't be fully cleared
- **Bug** (production, reported with screen recording 16 Nov 2026): On the Users modal, pressing backspace on the Commission % or Upfront Collection % fields left a stuck `0` behind, and any new digit got prefixed by that 0 (`010`, `0015`, etc.).
- **Root cause** (`pages/admin/UserManagement.js`): both `onChange` handlers did `parseFloat(e.target.value) || 0`. When the user cleared the input, `e.target.value === ""` → `parseFloat("") === NaN` → `NaN || 0 === 0`, so the state collapsed to 0 and re-rendered with `"0"` glued to the start of further typing.
- **Fix**: switched both inputs to the "empty-string allowed" controlled-input pattern — `value` renders `''` when the state is blank/null, and the `onChange` keeps `''` in state instead of coercing to a number. `handleSubmit` now defaults a blank commission to `0` and a blank upfront to `50` (the original fallback) before sending to the API, so backend contract is untouched.
- **Verified**: Parse clean. The old "stuck 0" behaviour is gone — the field renders truly empty after backspace, new digits are not prefixed, and the submit path still writes safe defaults when the field is left blank.

## Recent (Feb 2026) — Retailer Orders dashboard: Tomorrow's Orders chip now auto-loads
- **Bug**: The "Tomorrow's Orders" summary chip on the Retailer Orders page always showed `Indents: 0 (0 qty)` on load; numbers only appeared after the admin went to the Indents tab and expanded the tomorrow's-date row (which triggered a widened date fetch).
- **Root cause** (`pages/admin/RetailerOrders.js`): `indentDateTo` default was `today` (IST). The initial `GET /api/retailer-indents?start_date=…&end_date=today` payload therefore excluded tomorrow's rows, so `dashboardStats.tomorrowIndentsCount/Qty` computed off that state were zero.
- **Fix**: Default `indentDateTo` is now `getISTDateWithOffset(1)` (tomorrow). Initial payload grows by one day, the Tomorrow chip populates on page load without the admin touching anything. The collapse-by-date default is unchanged, so the Indents tab view behaviour is unchanged for the other dates.
- **Verified**: Backend returns tomorrow's indent when `end_date` includes it (1 indent for 2026-11-16 in preview); parse clean.

## Recent (Feb 2026) — Bulk Invoice: strict one-invoice-per-retailer-per-day guard
- **User ask**: a second Bulk Invoice click should never create a duplicate invoice for a retailer that already has one for the day — even if more plan qty was added in between.
- **Fix** (`bulk_dispatch_and_invoice`): added a pre-check at the top of every indent iteration: `db.retailer_invoices.find_one({"retailer_id", "invoice_date": dispatch_day})`. If a match exists, the row is pushed into `results` as `status: "skipped"` with `invoice_number` echoed back and `error: "Invoice ‹number› already exists for this retailer on ‹date›. Skipped to avoid a duplicate."`. No dispatch / invoice is created.
- **Behaviour change**: previous "partial → delta" flow is intentionally gone per the user's strict requirement. The e2e test `test_bulk_invoice_plan_e2e.py::test_partial_delta_and_skip` was updated — second bulk after a plan top-up now asserts `skipped` with `"already exists"` instead of a delta success.
- **Verified live** (cURL, 15 Nov 2026): Set up `retailer=Wholesale`, pre-inserted `invoice DUP-PRE-001` for 2026-11-15, created a plan + indent for a fresh product. Bulk endpoint returned HTTP 200 with:
  `{"status":"skipped","invoice_number":"DUP-PRE-001","error":"Invoice DUP-PRE-001 already exists for this retailer on 2026-11-15. Skipped to avoid a duplicate."}`. No new invoice or dispatch was created.

## Recent (Feb 2026) — Bulk Invoice qty bug: multi-variant plan was dividing fractionally
- **Bug** (reported from production on Sanmati SM, Pashan invoice SAN-INV-15NOV2026-001): Dispatch Planning had **Bottle Gourd 1 @ 300+gm + 1 @ 600+gm**, but the invoice came out as 1 + **0.5** instead of 1 + 1. Same pattern on Cauliflower.
- **Root cause** (`bulk_dispatch_and_invoice`): the old code computed `budget = min(remaining_plan, indent_qty − dispatched)` and then split that budget *proportionally* across the plan variants using `share = pe.planned_qty / total_planned`. When plan qty exceeded indent qty (e.g. plan 2, indent 1), the proportional split produced fractional qtys per variant (0.5 + 0.5). Even when they were equal (plan 2, indent 2) the `round(share × budget, 3)` call could lose a half-unit on one variant if invoiced history was non-zero.
- **Fix**: dropped the indent-based cap entirely (user's standing rule: "ONLY dispatch quantities that exist in the Dispatch planning data"). Budget per product is now simply `planned_total − already_invoiced`. The per-variant loop iterates plan entries, dispatches **exactly** `pe.planned_qty` from a running budget that is decremented as each variant is consumed. No more proportional rounding, no more half-units. Removed the now-unused `retailer_dispatches` Mongo roundtrip.
- **Verified live** (cURL, 15 Nov 2026): Set up a Sanmati-shaped scenario in preview — 1 indent for "Test Bottle Gourd" qty 2 @ 300+gm; plan for same retailer `1 @ 300+gm (₹18) + 1 @ 600+gm (₹36)`. After bulk invoice:
  - Before fix: 0.5 + 0.5 (total ₹27)
  - After fix: `qty=1.0, mrp=18.0` + `qty=1.0, mrp=36.0` → net_payable **₹54** ✅ matches the plan exactly.
- The earlier `test_bulk_invoice_plan_e2e.py` test suite still applies (plan-driven budgets with delta on second bulk run); no assertions needed updating.

## Recent (Feb 2026) — Bulk Invoice hard-block on unresolved Dispatch Planning rows
- **Ask**: If a product in today's Dispatch Planning has neither a qty entered nor "Not available" ticked, the whole Bulk Invoice run must refuse to start and list every such product so the admin can finish planning first.
- **Fix** (`backend/routes/retailer_portal.py::bulk_dispatch_and_invoice`): Added a pre-check right after `plans_today` is loaded. For every plan doc on that date:
  - `not_available == True` → ignored (resolved)
  - Otherwise compute `planned_total = sum(v.planned_qty for v in variants) or planned_total_qty`
  - If `planned_total <= 0` → the product is unresolved
  If the unresolved list is non-empty, the endpoint raises HTTP 400 with: *"Please enter quantity in Dispatch Planning or tick 'Not available' for: ‹Prod A›, ‹Prod B› and N more. Then retry Bulk Invoice."* No dispatches/invoices are created for anyone.
- **Verified** (preview, 15 Nov 2026):
  - Inserted a dummy plan `{planned_total_qty: 0, not_available: False, product_name: "Test Potato (Unresolved)"}` → bulk endpoint returned 400 with the exact message above.
  - Inserted `{planned_total_qty: 0, not_available: True}` → bulk endpoint returned 200 (guard correctly skips `not_available=True` rows).
  - Clean state (no saved plan docs) → bulk endpoint ran normally, per-retailer `"No dispatch plan found"` skips still emitted for retailers without a plan.

## Recent (Feb 2026) — Per-page retailer/date header & footer on every invoice print
- **Problem**: The `position:fixed` approach I used earlier for the repeating invoice header/footer is unreliable in Chrome across versions — the header appeared only on the first printed page of multi-page invoices, so stapled bundles still got mixed up.
- **Fix** (`pages/admin/RetailerOrders.js`): Replaced the `position:fixed` scheme with the cross-browser-reliable **`<thead>` / `<tfoot>` in a wrapping `<table class="print-page-wrapper">`** pattern:
  - `<thead>` carries the page-header (Invoice # | Retailer | Date).
  - `<tfoot>` carries the page-footer (same info, right-aligned).
  - CSS sets `display: table-header-group` / `table-footer-group` so browsers natively repeat these on every printed page (works in Chrome, Firefox, Safari, Edge).
  - Applies to **both** single-invoice print (one-click Hindi Print button) and the bulk-invoice auto-print window since they share `buildInvoiceBodyHtml`.
- **Verified**: Parse clean; `grep` confirms each invoice now renders `<table class="print-page-wrapper"><thead>...pageHeaderCell...</thead><tfoot>...pageFooterCell...</tfoot><tbody>...invoice body...</tbody></table>`. Preview admin login is still blocked by the earlier sync-from-production password overwrite, so a live screenshot was skipped — the user can validate on their next print.

## Recent (Feb 2026) — One-click Hindi invoice Print + fixed per-sub-zone colour palette
- **Invoice Print simplified**: Replaced the Download icon → language popup → preview → print flow (4-5 clicks) with a single **Printer** icon per invoice row (`data-testid="invoice-print-{id}"`). Click directly calls `downloadInvoicePdf(invoice, 'hi')`, so the browser's print window opens instantly in Hindi with English product names in brackets. The old language-selection dialog is untouched (still exported on the state) but no longer reachable from the Invoices table. Applies to both admin and staff views since they share `RetailerOrders.js`.
- **Zone colours (bug from production)**: `Pune East 1 (Hadapsar)`, `Pune East 2 (Keshavnagar)` and `Pune South (Kothrud)` all hashed to green-ish shades, so three same-family zones looked identical. Replaced the hash-only picker with a family-aware resolver:
  1. Strip family prefix (`Pune Central | East | South | West | North`) via regex.
  2. Use the numeric sub-zone suffix (`1`, `2`) to pick a slot in that family's palette.
  3. Fall back to the hash picker only for truly unknown zones.
  New palettes per family (3 slots each): Central = blue / sky / indigo, East = green / emerald-200 / lime, South = yellow / amber / orange, West = purple / fuchsia / violet, North = pink / rose.
- **Verified**: Node simulation confirms `Pune East 1 (Hadapsar)` → green, `Pune East 2 (Keshavnagar)` → emerald-200, `Pune South (Kothrud)` → yellow, `Pune West (Baner)` → purple — four visibly distinct colours across the Indent/Dispatch/Invoice tabs. Parse check clean. (Preview admin UI-smoke-test was blocked because an earlier `sync-from-production-full` overwrote the preview admin password hash — unrelated to this change.)

## Recent (Feb 2026) — Invoice print: per-page header/footer & Hindi-default bulk auto-print
- **Problem 1**: Multi-page invoices were getting mixed up on the print table because only the first page showed the retailer / invoice number.
- **Problem 2**: Bulk Invoice (from Indents) only generated invoices — admin then had to open each invoice and print it individually. Field staff needed Hindi product names with the English name in brackets on the printout.
- **Fix** (`pages/admin/RetailerOrders.js`):
  - Refactored `downloadInvoicePdf` to extract `buildInvoiceBodyHtml(invoice, lang)` (reusable body markup) and a single `INVOICE_PRINT_CSS` block.
  - Repeating `position:fixed` **page-header** ("Invoice: XYZ | Retailer: ABC | Date: 14 Nov 2026") and **page-footer** rendered on every printed page via `@media print`. Body padding adjusted so content doesn't overlap.
  - Added `printInvoicesBulk(invoices, lang='hi')` — opens one print window containing every invoice separated by `page-break-before: always`, auto-triggers the browser print dialog.
  - Hindi (and Marathi) rendering now shows `<Hindi name><br/><small>(English name)</small>` so a shopkeeper reading a Hindi invoice can still cross-check the SKU. Google Fonts "Noto Sans Devanagari" is embedded in the print CSS.
  - `submitBulkInvoice`: after backend success, fetches every freshly-created invoice via `/api/retailer-invoices/{invoice_id}` and feeds them into `printInvoicesBulk(invoices, 'hi')`.
  - Single-invoice language dialog now **defaults to Hindi** (previously English) per the same user ask.
- **Fix** (`backend/routes/retailer_portal.py::bulk_dispatch_and_invoice`): each `success` entry in the response now carries `invoice_id` alongside `invoice_number` so the frontend can hydrate the invoice for printing without an extra lookup.
- **Verified live** (Playwright, 15 Nov 2026): Clicking the per-row download icon on WHO-INV-13NOV2026-002 opened the Print Invoice dialog with "हिं Hindi" preselected (orange ring). Confirming printed to a popup whose HTML carried `class="page-header"`, `class="page-footer"`, Devanagari glyphs (आलू / प्याज / etc.), and the inline bracketed-English markup (`font-size:10px;color:#555` inside the product cell). Backend GET `/api/retailer-invoices/{id}` returns full `items`+`credit_note_adjustments` needed for the bulk print.

## Recent (Feb 2026) — Rejection Loss modal: shop names, churned toggle, search
- **Problems** (all three called out in the same user message):
  1. Rows showed owner names (Chelaram, Maya Mane) instead of shop names for retailers that had been churned — because the main `retailers` state is seeded from `/api/retailers` which excludes churned, so the lookup fell back to `rej.retailer_name` (owner).
  2. No way to hide churned retailers from the drilldown.
  3. No search box — the admin had to scroll to find a specific retailer.
- **Fix** (`pages/admin/RetailerOrders.js`, Rejection Loss Details modal):
  - New state: `allRetailersWithChurned` lazy-fetched once per session when the modal opens (`GET /api/retailers?include_churned=true`). Used as the name-source so every retailer resolves to `company_name` (shop name).
  - Each L1 row now carries an `is_churned` flag; a small gray "Churned" chip is rendered next to the shop name when true.
  - Toolbar at the top of L1: pill toggle "All Retailers" / "All Retailers (Except Churned)" + a search input that filters the visible rows live by shop name. The breadcrumb below the title mirrors the toggle ("All Retailers" vs "All Retailers (Except Churned)"). Toolbar is hidden when the modal was opened via the single-retailer shortcut flow.
- **Verified live** (Playwright, 14 Nov 2026): Modal opened → row 1 was "Chelaram" before and now reads "Puneri Fresh Mart" with a "Churned" chip; clicking "All Retailers (Except Churned)" dropped Puneri Fresh Mart / Shreenath Dairy / Poona General Stores / Balaji Agro Mart from the list and promoted Gautam GS to rank 1; typing "Puneri" in the search filtered the list to just Puneri Fresh Mart (139 rej qty, 79.9%, ₹3,530).

## Recent (Feb 2026) — "Select all" credit notes in the Record Invoice Payment modal
- **Problem**: When applying credit notes against a pending invoice, the admin had to tick each CN one-by-one. Retailers with 20+ open CNs made this painful.
- **Fix** (`pages/admin/RetailerOrders.js`, Record Invoice Payment modal): Added a single top-row checkbox labeled "Select all (X/total)" above the CN list. Toggling it on replaces `selectedCreditAdjustments` with every pending CN pre-filled at its full `pending_amount`; toggling off clears every CN selection. The checkbox renders with a native `indeterminate` state when only some CNs are picked individually. Hidden entirely when there is ≤ 1 pending CN (keeps the UI clean for small retailers).
- **Verified live** (Playwright, 14 Nov 2026): Jai Bhawani Traders Mundhwa invoice JAI-INV-30OCT2026-001 → 22 pending CNs. Modal opened with "Select all (0/22)"; one click flipped to "Select all (22/22)", every CN row became ticked, each was pre-filled with its individual pending amount (e.g. CN-JAI-1141 pre-filled ₹28 of ₹28), and the Total Credit Applied chip read ₹668.

## Recent (Feb 2026) — Zone header colours consistent across Indent / Dispatch / Invoice
- **Problem**: The zone-header map only recognised the canonical names `Pune Central / East / South / West`, so any sub-zone in the retailer data (`Pune East 1`, `Pune East 2`, `Pune South 1`, `Pune North`) fell through to the gray fallback and every sub-zone looked identical across the Indents, Dispatches, and Invoices tabs.
- **Fix** (`pages/admin/RetailerOrders.js`): Added `zoneBgClass(zoneName)` — honours the explicit `ZONE_BG` map for the four canonical zones, otherwise hashes the zone string and picks a stable class from a 10-colour palette (sky / emerald / amber / rose / cyan / fuchsia / lime / indigo / pink / teal). All three tabs now call `zoneBgClass(zone)` instead of `ZONE_BG[zone] || gray`, so the same zone renders in the same colour everywhere.
- **Verified live** (Playwright, 14 Nov 2026): Pune South → yellow, Pune West → purple, Pune East 1 → pink, Pune East 2 → indigo, Unassigned → gray — identical across Indents / Dispatches / Invoices.

## Recent (Feb 2026) — Route Plan: Print guard + null-crate distinction, historical lookup
- **Print guard**: both the global "Print" button and each zone's "Print" button now refuse to open the print window when **any retailer in the scope has a blank crate count**, and surface a toast listing the offending retailer(s): e.g. *"Fill crate count before printing — blank for: Anjali Supermarket, Handewadi (Pune East 1), ..."*. 0 is treated as a **valid explicit value** per the user's instruction (a retailer can legitimately need 0 crates).
- **Null vs 0 distinction**:
  - Backend `routes/route_plan.py` → `RetailerInRoute.crate_count` is now `Optional[int] = None`. Freshly generated plans emit `crate_count=None` (true blank) for every retailer.
  - Frontend `RoutePlan.js` → Crates input treats empty string as `null` (not 0); the guard only fires on `null/undefined`; zone totals still sum `(r.crate_count || 0)`.
- **Historical view**: already supported by the existing `GET /api/route-plan?date=YYYY-MM-DD` — saved per-date documents in `route_plans` are the single source of truth. Changing the date picker on the Route Plan tab pulls whatever was saved/autosaved for that date; if nothing was saved, retailers come back with blank crates so the admin can fill them in retrospectively.
- **Testing**:
  - cURL: Fresh generate returns `crate_count=None` per retailer; after save with `crate_count=7` on one retailer, GET returns `7` for that row and `None` for the others — null persists cleanly through the Pydantic model.
  - Playwright: Clicking the Pune East 1 Print button with all three retailer crates blank raised the exact toast message; after typing 4 in each cell, the Total Crates chip went to 12 and the subsequent Print click no longer triggered a guard toast.
- **Test file update**: `tests/test_route_plan.py::test_crate_count_math` now accepts `crate_count in (None, 0)` on a freshly regenerated plan.

## Recent (Feb 2026) — Route Plan: editable crates, zone Print/Save, auto-save, column reorder
- **Problem**: Route Plan auto-computed crate counts at `ceil(qty/30)` with Crates stuck as the right-most column (off-screen on most laptops) and no way to override. There was only one global Save/Print at the top.
- **Fix**:
  - **Backend** (`routes/route_plan.py`): `calculate_crate_count()` now returns 0 always. A freshly generated plan emits `crate_count=0` for every retailer and `total_crates=0` for every zone; saved plans persist whatever crate count the user types. Vehicle suggestion still auto-picks Auto/Tempo from `total_crates`.
  - **Frontend** (`pages/admin/RoutePlan.js`):
    - Crates is now an inline editable `<input type="number">` (blank placeholder when 0). Column order reordered to `S.No / Retailer / Area / Qty / Crates / Assigned To` so the Crates input sits well inside a 1920-wide viewport — no horizontal scroll.
    - Each zone header gained its own **Print** and **Save** buttons (alongside the existing Suggested Vehicle select).
    - **Auto-save**: 1-second debounced `POST /api/route-plan` fires after any crate edit, vehicle change or drag-reorder. A chip in the top bar cycles "Auto-saving… → ✓ Auto-saved → idle" (also shows "Auto-save failed" on error). Manual Save button still works and reloads the server copy.
    - Shared `buildPrintHtml(zones)` renders summary-only tables (S.No / Retailer / Area / Qty / Crates / Assigned To) — used by both the global Print and each zone's Print.
  - Tests updated: `tests/test_route_plan.py::test_crate_count_math` now asserts `crate_count==0` and `total_crates==0` on a fresh plan; `test_route_plan_bug_fix.py` and `test_route_plan_sep3.py` relaxed the `total_crates>0` assertion to `>=0`.
- **Verified live on preview (14 Nov 2026)**:
  - Playwright: 7 editable Crates inputs rendered; 4 zone Print + 4 zone Save buttons present; typing 3 into Anjali Supermarket's crate cell → header chip showed "✓ Auto-saved" and zone counter updated to "3 crates".
  - cURL round-trip: `GET /api/route-plan?regenerate=true` → all `crate_count=0`; `POST` with crate_count=5 → persisted; reload → crate_count=5.

## Recent (Feb 2026) — Overtime hours now accepted on Absent / 0-regular-hour rows
- **Problem**: on the Attendance screens (staff `/staff/attendance` and admin `LaborCosts`), the Retail OT and QC OT inputs were disabled whenever a labour was marked Absent, so staff couldn't log a short OT session for someone who didn't put in a regular shift.
- **Fix**:
  - **Frontend** (`pages/staff/Attendance.js`, `pages/admin/LaborCosts.js`):
    - Retail OT / QC OT inputs are no longer gated by `record.present`; they stay editable on any row.
    - `updateAttendance` now auto-flips the row to **Present** the moment `retail_ot_hours + qc_ot_hours > 0` on an Absent row — but **keeps `working_hours=0, retail_hours=0, qc_hours=0`** so the "OT without regular hours" state is preserved until the user explicitly sets regular hours.
    - Fixed a latent display bug where `working_hours || 9` coerced an explicit 0 into 9; replaced with `?? ''` in the input and `?? 9` in the totals.
    - `saveAttendance` payload now sends `working_hours ?? 9` so an explicit 0 is preserved on the wire.
  - **Backend** (`routes/labour.py` single + bulk endpoints):
    - Validation `present=True && working_hours<=0` now passes when `overtime_hours > 0` (OT-only workday). Error message updated to "working hours > 0 (or log overtime hours)".
- **Verification** (preview, 14 Nov 2026):
  - `POST /labour-attendance/bulk` with `present=true, working_hours=0, overtime_hours=2, retail_ot_hours=2, daily_rate=400, overtime_rate=88.8` -> 200 OK, stored `retail_payment=177.6, total_payment=177.6`.
  - Same payload with `overtime_hours=0` -> 400 (guardrail intact).
  - Playwright: typing 2 into Anand Mangle's Retail OT box flipped Present chip to green, OT HRS cell -> 2, Working Hrs stayed at 0, header Overtime Hrs -> 2.0.

## Recent (Feb 2026) — Bulk Invoice now respects Dispatch Planning (partial + resumable)
- **Problem**: the original `POST /api/retailer-indents/bulk-dispatch-invoice` dispatched the *entire indent quantity* for every selected retailer. Users wanted it to honour the `dispatch_plans` collection instead so that an admin could plan partial deliveries and the bulk button would only invoice what was actually planned (and re-clicking later would pick up any newly-added planned qty).
- **Fix** (`backend/routes/retailer_portal.py::bulk_dispatch_and_invoice`):
  1. For each selected indent, resolve the per-retailer-per-product planned qty from `dispatch_plans` keyed on `(plan_date == indent.indent_date, retailer_id, product_id)`. Items without a matching plan row are **skipped** (not dispatched).
  2. Remaining-qty math: `remaining = planned_qty − sum(already-invoiced qty for this retailer/product/date across prior dispatches that are linked to an invoice)`. If `remaining <= 0` for every item, the row is reported as `skipped: fully_invoiced`. If `remaining > 0` for a subset, only those items are dispatched & invoiced — supports true partial invoicing.
  3. **Product aggregation (HIGH-sev bug fix)**: plan rows can have differing `variant_name` from the indent row (Auto-Allocated plan vs indent-chosen variant). Items are now grouped by `product_id` before matching so a variant-name mismatch no longer drops the whole row. Indent variant/MRP is preserved on the dispatched item.
  4. Second click after more plan qty is added picks up only the *newly* planned-but-uninvoiced quantity (verified via e2e test below).
- **Frontend** (`pages/admin/RetailerOrders.js`): Bulk Invoice modal now shows a per-retailer "Re-invoice" badge (instead of the old "Already dispatched" lock) when there are still-planned-but-uninvoiced items — the row stays selectable so the admin can top-up invoice the residual qty. Results panel labels preserved.
- **Regression**: `backend/tests/test_bulk_invoice_plan_e2e.py` — covers (a) skip-when-no-plan, (b) partial dispatch when plan qty < indent qty, (c) resume dispatch when plan qty is later increased, (d) full-skip when every item already fully invoiced. All green.
- **Known matching rule** (confirmed with user via ask_human): match on Date + Retailer + Product ID (variant name ignored).

## Recent (Nov 14, 2026)
- **Bulk Invoice from Zone header (Indents tab, today only)**: one click on the per-zone "Bulk Invoice" button opens a modal listing every retailer in that zone with a pending indent for today. All eligible rows are pre-selected; retailers whose indent already has a dispatch/invoice for today are shown as DISABLED with the reason "Already dispatched" (checkbox locked out so they can't be included). Confirm runs the new backend route `POST /api/retailer-indents/bulk-dispatch-invoice` which, for each selected indent, (a) resolves MRP via `daily_mrp` with today's date → falls back to latest-known MRP across any date, (b) reuses `_create_retailer_dispatch_impl` so indent-status recompute, stock-sync and idempotency behave exactly like the single-row flow, (c) calls `create_retailer_invoice` so the CN auto-adjust, atomic invoice# counter and dispatch→invoice claim all fire the same way. Response returns per-indent results (`success` / `skipped` / `failed` + reason) plus a summary; the modal shows a results panel with Success/Skipped/Failed counts and per-row outcomes. All three list tabs (Indents, Dispatches, Invoices) reload after submit so the newly-invoiced rows move across. Testid vocabulary: `bulk-invoice-btn-<YYYY-MM-DD>::<zone>`, `bulk-invoice-modal`, `bulk-invoice-select-all`, `bulk-invoice-row-cb-<id>`, `bulk-invoice-confirm-btn`, `bulk-invoice-summary`, `bulk-invoice-result-<id>`.
- **Zone + Date header bars slimmed down on Indents/Dispatches/Invoices tabs** and now expose `Qty <total>` and `Avg <avg>/retailer` chips next to the existing retailer count, so admin can triage a zone at a glance without expanding. Date headers render at ~29px vs ~57px for data rows.
- **Testing**: iteration_90 — backend 6/6 pytest (`/app/backend/tests/test_bulk_dispatch_invoice.py` covers single success, skip-on-existing-dispatch, 3-in-one-call, 403 for retailer role, 400 for empty list, graceful failed-not-500 for unknown id). Frontend end-to-end verified by the testing agent: thin headers measured, buttons gated to today only, Pune West real-UI submit returned `Success: 1 · Skipped: 0 · Failed: 0` with invoice `SAN-INV-14NOV2026-001`, then all 5 dispatches/invoices/counters/CN-adjustments rolled back and snapshot-diffed clean.

## Recent (Nov 13, 2026)
- **Retailer Bulk Payment flow**: one lump-sum payment auto-allocated across a retailer's pending invoices oldest-first. New routes: `POST /api/retailer-payments/bulk-preview` (dry-run), `POST /api/retailer-payments/bulk` (commit), `GET/DELETE /api/retailer-advances`. Each allocation becomes a normal `retailer_payments` row with shared `bulk_payment_id` + `is_bulk=true` so existing edit/view/delete endpoints keep working at the individual level.
- **retailer_advances collection** (new): captures excess money that doesn't fit the pending (user wanted to accept overpayments as advance credit). Fields: id, retailer_id, retailer_name, amount, remaining_amount (starts == amount), status (available/partial_used/fully_used), source (bulk_payment_overflow / allocation_deleted / manual), source_ref (bulk_payment_id OR payment_id), payment_date, mode, reference_number, remarks, recorded_by, created_at. Future "apply advance against new invoice" flow can consume these.
- **Delete-prompt wiring**: DELETE `/retailer-payments/{id}?convert_to_advance=true` creates an advance from the deleted amount. Frontend offers "Delete only / Convert to Advance" on any BULK row, wired across all three delete code paths (Edit Invoice modal, Payment History modal, Payment Audit modal).
- **Receivable formula alignment (critical)**: backend's `_compute_bulk_allocation` now mirrors the frontend's `getEffectiveNetPayable`. For 100%-upfront retailers on post-changeover invoices, uses `gross × (1-commission%)` instead of the stored (possibly stale) `net_payable`. Credit-note deduction uses `sum(credit_note_adjustments.adjusted_amount)`, not the drifting `total_credit_adjusted`. Verified against UI for Welcom SM Rajaram Bridge: all 14 open invoices' bulk `pending_due` match the UI's Pending column exactly (2330.4, 1811.2, …). Total Pending 27,909.6 matches the By Outlet summary.
- **Floating-point tolerance fix**: Invoices table's `isExcessPaid` now uses `paid - receivable > 0.01` instead of strict `>`, so a correctly-paid invoice like 08OCT (2827.2 - 496.8 = 2330.3999... vs stored 2330.4) no longer flips to "Excess Paid".
- **UI**: green "Bulk Payment" button in the Invoices tab filter row (data-testid `bulk-payment-btn`). Disabled grey until a retailer is picked. Modal shows retailer name, Total Pending, Open Invoices, Advance Available, live oldest-first allocation preview, overflow info banner. BULK chip on every allocation row across Payment History / Edit Invoice / Audit lists (hover reveals bulk ref#). Non-finite amounts guarded (400 "amount must be a finite number").
- **Testing**: 37/37 pytests (11 bulk + 6 edge + 12 variable + 8 fixed). 4 iterations with testing agent (iter_87 → iter_89). Known remaining minor items (idempotency on double-submit, legacy stored `remaining_amount` drift) deferred. — new `fixed_expense_payments` collection + 4 routes (`GET/POST /api/expenses/fixed/{id}/payments`, `PUT/DELETE /api/expenses/fixed-payments/{id}`) + batch `GET /api/expenses/fixed-payments?from_date=&to_date=` for the export flow. `_recompute_fixed_expense_totals_from_payments` keeps the legacy capitalised `status` field in sync alongside `payment_status`. The 9 pre-existing fixed_expenses rows were locked via the one-shot migration; a protected admin endpoint `POST /api/expenses/fixed/lock-legacy-payment-status` is idempotent for production. Cascade-delete payments when a fixed expense is deleted. All 8 fixed-expense pytests + 12 variable-expense pytests pass (20/20).
- **Fixed Expenses UI**: green ₹ button next to Mark Paid / Edit / Delete — visible when `status !== 'Paid'` OR `payment_status_locked`. Record Payment modal with summary chips (Amount / Already Paid / Pending / Status), amber "Historical expense. Status is locked..." banner for locked rows, entry form, and payment history (edit/delete). State namespace `showExpensePaymentModal` / `expensePaymentForm` kept separate from the existing SALARY payment modal. `getStatusBadge` now renders a **Partially Paid** amber chip; the Paid / Pending summary cards now use `paid_amount` / `pending_amount` so partial payments reflect accurately (verified: 2000 total, 800 paid → Paid ₹800 / Pending ₹1,200).
- **Variable Expenses Excel export now includes Payments details**:
  - Main `Variable Expenses` sheet gains three new columns: `Paid Amount (₹)`, `Pending Amount (₹)`, `Payments Recorded`. Legacy `Paid` rows (no `paid_amount`) fall back to full amount so Paid-card totals match the export.
  - A new `Payments` sheet is added when any payment exists in the current filter range, listing: S.No, Expense Date, Category, Description, Expense Amount, Paid To, Payment Date, Amount Paid, Payment Mode, Reference, Remarks, Paid By, Recorded By, Recorded At + a `TOTAL PAYMENTS` summary row.
  - The Payments sheet now respects all active filters (date range + category + status + paid-by) — payments from expenses hidden by other filters are dropped so totals match the main sheet.
  - Backend adds `GET /api/expenses/variable-payments?from_date=&to_date=` for one-shot payment fetch (no N+1).
- **Shared modal fix**: locked historical rows no longer show the contradictory "Already Paid ₹0 / Pending ₹27,500 / Paid" header. When `payment_status_locked && payment_status/status==='paid'`, the modal shows Already Paid = amount, Pending = 0. Applied to both Variable + Fixed expense Record Payment modals.
- **Pytest regression suite**: `tests/test_fixed_expense_payments.py` (8 tests) + `tests/test_variable_expense_payments.py` (12 tests) + `tests/test_retailer_bulk_payment*.py` (17 tests) = 37/37 pass. Testing agent iter_86 → iter_89.

## Recent (Nov 13, 2026) — Fixed Expenses Record Payment + Variable Export earlier in session
- **Fixed Expenses: Record Payment flow (mirror of Variable Expenses)**
- **Variable Expenses: per-row Record Payment button with Procurement-style payment history** — each expense can now carry multiple payment events in a dedicated `variable_expense_payments` collection, each with amount/date/mode/reference/remarks/paid_by. 4 new backend routes (`GET/POST /api/expenses/variable/{id}/payments`, `PUT/DELETE /api/expenses/variable-payments/{id}`) + a `_recompute_expense_totals_from_payments` helper. DELETE on the parent expense cascade-deletes its payment history.
- **Status-preservation safety (CRITICAL requirement from user)**: every pre-existing expense was marked `payment_status_locked=true` via a one-shot migration (1579 docs on preview). The recompute helper never touches `payment_status / paid_amount / pending_amount / payment_date / payment_mode / payment_reference` on locked rows — staff can retro-fill audit details without any chance of a Paid historical row flipping to Pending. New expenses carry `payment_status_locked=false` and follow the normal pending→partial→paid recompute. A protected admin endpoint `POST /api/expenses/variable/lock-legacy-payment-status` is idempotent for production rollout.
- **Frontend (`VariableExpenses.js`)**: green ₹ button in the row actions visible when the expense is NOT fully-paid OR is a locked historical row; opens a Record Payment modal (expense summary + entry form + payment-history table with edit/delete). Amber "Historical expense. Status is locked..." banner surfaces on locked rows. The View (eye) modal now also shows the Payment History with edit+delete controls so users can correct/remove entries even after an expense is fully Paid. Modal summary chips auto-refresh after submit/edit/delete (loadExpenses returns the list; the modal's expense reference is replaced in state). All interactive elements carry `data-testid` for test automation.
- **Testing**: backend 12/12 pytest (`tests/test_variable_expense_payments.py` - full lifecycle, locked-preservation, non-cash reference validation, cascade delete, last_payment_* clearing on delete, admin-only lock migration). Frontend verified end-to-end by testing agent iterations 84 → 85 (final 14/15 UX checks; stale-state bug in iter_85 fixed by preferring the active modal when resolving the parent expense for edit/delete).

## Recent (Nov 11, 2026)
- **RetailerOrders: date-first, zone-within-date grouping on Indents, Dispatches AND Invoices tabs** — when a date range spans multiple days, all three list views now split rows under a dark-slate **date header** (newest-first) and nest the zone groups underneath. Single-day ranges still render a date header per the user's explicit request. Added `groupByDateThenZone(items, dateField)` helper reusing `groupByZone` internally; date collapse state kept per tab (`indentDateCollapsed`, `dispatchDateCollapsed`, `invoiceDateCollapsed`), zone collapse keys are now `${date}::${zone}` so expand state is scoped to the right date. Verified end-to-end on preview Oct 28 → Nov 4 range: date headers (04 Nov 3 indents, 03 Nov 26 indents, 30 Oct 34 indents, 29 Oct 2 indents) each exposing their zone sub-groups; same pattern confirmed on Invoices tab.

## Recent (Nov 10, 2026)
- **RetailerOrders: Zone grouping now live on Indents, Dispatches AND Invoices tabs (admin + staff)** — all three list views roll up retailers by zone with collapse/expand headers, matching the Route Plan ordering (Pune Central → East → South → West, then alphabetical). Verified end-to-end on preview (Oct 30 - Nov 2 range: 60 indents / 61 dispatches / 60 invoices split across 6 zone headers for admin AND for staff Vanita Chopade). State kept per-tab (`indentZoneCollapsed`, `dispatchZoneCollapsed`, `invoiceZoneCollapsed`).
- **Data drift noticed (not fixed)**: at least one retailer carries `zone="Pune South "` with a trailing space, so Pune South shows up TWICE in each list. A targeted `db.retailers.update_many({zone: {$regex: "^\\s+|\\s+$"}}, ...)` trim would collapse them. Flagged for admin — not run live yet to avoid blind DB writes.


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
- **Daily P&L Product tab: category/sub-category grouping + retailer-breakdown drill-down (Feb 2026)**:
  - Admin's Dashboard "Products" sub-tab (`admin/Dashboard.js`) was a flat 50-200 row table with no hierarchy. Rebuilt as a 2-level collapsible grid:
    1. **Grouping**: products roll up by `category` (Fruits / Vegetables / Exotic / Flowers / Sprouts / Others, plus a **Combos/Mixes** bucket keyed off the product-name regex) and inside each category by `product_type` (Hard / Semi Hard / Leafy / Unclassified). All headers are collapsed by default.
    2. **Aggregates on each header row**: Sales, Qty, COGS, COGS Qty, Wastage, Rejection, Commission, Gross P/L, Margin% and ₹/Unit are computed from children (not averaged) so a sub-group's Margin% is `aggregate_gross / aggregate_sales` and ₹/Unit is `aggregate_gross / aggregate_qty`. Retail vertical shows 12 cols (adds Rejection + Commission); All / QC show 10.
    3. **S.No column**: new leftmost column; S.No resets per sub-group; TOTAL row S.No is '-'.
    4. **Product detail modal → date rows expandable**: each date row now toggles a nested retailer-wise breakdown built client-side from the existing `line_items[]` payload — no new backend endpoint. Retailer rows show Customer, Sales, Qty, Avg SP, COGS, COGS Qty, Avg PP, Wastage, Wastage%, (Retail: Rejection, Commission), Gross P/L, Margin%.
  - **Rejection reconciliation**: parent date row's rejection comes from `/api/retailer-rejections` (MRP × avgPP/avgSP), while child line items only have `rejection_cogs`. Children now receive a share of the parent's rejection (`parentRejection × child.rejection_cogs / Σ rejection_cogs`, fallback: sales-weighted). Per-customer Gross P/L is then recomputed from the allocated share so children sum to the parent (verified: Elaichi Banana 2026-10-02 → parent Rej ₹906.28 vs child sum ₹905 (Δ₹1.28); parent Gross −₹1638.72 vs child sum −₹1637 (Δ₹1.72); sales/commission exact).
  - **Wastage % consistency**: per-customer Wastage % now mirrors the parent day's `wastage_pct` so children show the same % as the row they sit under.
  - Verified end-to-end via testing agent (iteration 78): 12/12 checklist items pass (headers, collapse-by-default, aggregate math, S.No reset, sort, All/QC/Retail column consistency, date-range updates, Combos/Mixes bucket, modal retailer breakdown). Rejection-mismatch bug flagged by iter 78 was patched and re-verified live after context recovery.
- **Daily P&L Breakdown table: Transport column added (Feb 2026)**:
  - Added a "Transport" column immediately right of Commission on the Daily P&L Breakdown table (`admin/Dashboard.js`) — retail view and the day-total row. Gross P/L now subtracts transport and GM% is recomputed accordingly.
- **Full brand rename: Mr Organix → VEZLO, with ONE central settings module (Feb 2026)**:
  - Problem: brand name 'Mr Organix' / 'MR ORGANIX' was hard-coded across invoice PDFs, revised invoices, indents, dispatch sheets, purchase orders, receipts, QC reports, wastage report, PDFs, OCR UI labels and backup filenames. Changing the brand meant touching dozens of files; worse, the strings drifted (e.g. mrorganix in backup filenames vs 'Mr Organix' on invoices).
  - Fix (single source of truth):
    1. **Backend `backend/company_settings.py`** — new module with constants: `COMPANY_NAME='VEZLO'`, `COMPANY_LEGAL_NAME`, `COMPANY_TAGLINE`, `COMPANY_ADDRESS` (unchanged — Taleranwadi/Kesnand/Pune), `COMPANY_PHONE`, `COMPANY_EMAIL` (kept as `mrorganixmushroom@gmail.com` per user instruction), `COMPANY_STATE`, bank details, `ACCOUNT_HOLDER='VEZLO'`, `AUTHORIZED_SIGNATORY='Ankush K.'`, `FILE_SLUG='VEZLO'` and `as_dict()` helper.
    2. **Backend route `GET /api/company-settings`** (new, no auth) in `routes/company_settings.py` — exposes those constants as JSON.
    3. **Frontend `src/config/companySettings.js`** — same baked-in DEFAULTS, `initCompanySettings()` hits the backend endpoint once at boot (wired in `App.js`), caches in-memory, and exposes `getCompanySettings()` synchronously so document-generation functions never await.
    4. All backend consumers updated: `pdf_generator.py` imports constants (invoice/revised-invoice PDFs); `routes/backup_data.py` uses `FILE_SLUG` for `VEZLO_Backup_{date}.xlsx`; `server.py` FastAPI title + MongoDB `appName` renamed to VEZLO/Vezlo; `backend/README.md` title.
    5. All frontend consumers updated to read from `getCompanySettings()`:
       - `pages/admin/QuickCommerce.js` — invoice HTML generator (company header, address block, signatory), printable indent report, OCR preview labels ("Total Qty (VEZLO)", header "VEZLO (Order Qty)", legend "VEZLO = Your allocated order qty")
       - `pages/admin/Procurement.js` — purchase receipt header + browser tab title
       - `pages/admin/RetailerOrders.js` — 3 report footers / company-name blocks
       - `pages/admin/WastageDashboard.js` — Wastage Report heading
       - `pages/admin/Backup.js` — download filename `VEZLO_Backup_{date}.xlsx`
    6. OCR data contract: internal field renamed `mr_organix` / `mr_organix_qty` → `vezlo_qty` across `ocr_indent_processor.py`, `routes/qc_indents_dispatches.py:189`, tests and the frontend consumer in `QuickCommerce.js:1665`. LLM prompt now describes the column visually (right-most numeric per-row allocation) instead of referring to the legacy header text.
    7. Stale `backend/server.py.bak` + `backend/server.py.backup` deleted; `/app/memory/*.md` + `image_testing.md` sanitised.
  - Acceptance: `grep -rin organix --include=*.{py,js,jsx,ts,tsx,html,json,css} --exclude-dir=node_modules,.git,.pytest_cache,test_reports,pytest /app/backend /app/frontend` → 2 matches, both the actual contact email `mrorganixmushroom@gmail.com` which user explicitly asked to keep. Backend regression (`pytest tests/test_vezlo_rebrand.py`): 5/5 pass. Testing agent iteration_73 verified end-to-end: invoice PDF header 'VEZLO', purchase receipt header 'VEZLO', Rate List PDF regression 200 OK, backup download filename `VEZLO_Backup_2026-10-16.xlsx`. Address & contact details on all documents unchanged.
- **DPR → Rate Changes → Download Rate List (PDF) with language picker (Feb 2026)**:
  - New `GET /api/dpr/rate-list/pdf?date=YYYY-MM-DD&lang=en|hi|mr` endpoint in `routes/rate_list_pdf.py` renders via headless Chromium (so Devanagari shapes correctly with the bundled Noto Sans Devanagari font). PDF shows VEZLO brand & logo, selected date, all active products grouped by category, variant = most-dispatched variant of the day (fallback: current MRP), empty variant column for non-variant products, alphabetical by category then product.
  - UI toolbar at the top of the Rate Changes tab (`pages/admin/RetailerOrders.js` ~12897) with date picker (`rate-list-pdf-date`), language select (`rate-list-pdf-lang` — English/हिंदी/मराठी) and download button (`rate-list-pdf-download`). File name `VEZLO-Rate-List-<date>-<lang>.pdf`.
  - Verified end-to-end by testing agent iteration_72: all 3 languages download valid 5-page PDFs (620-657 KB each), loading state + success toast work, button disabled during generation.

- **Retailer order page: pack-size chip now visible on every row, including filled ones (Feb 2026)**:
  - Problem: on the retailer order-creation page, weight-only products only showed the variant text on the clickable button. Once a retailer tapped it and the row flipped to the +/- control, the pack-size vanished from view — on mobile you couldn't tell whether the `1` next to Carrot meant 1 x 250 gm or 1 x 500 gm.
  - Fix (`pages/retailer/Dashboard.js`, catalog render): added a blue inline chip right beside the product name for every weight-only row (`data-testid="pack-chip-{product_id}"`), showing the comma-joined pack sizes (e.g. `(500+ gm)`, `(50 gm Packet / 100+ gm)` for genuine multi-pack products). The pre-existing `(1 Piece of 250 gm)` chip for Piece/Packet products is kept as-is - the new chip only fills in weight-only rows that were missing a label.
  - Quantities, prices and the order flow untouched.
  - Mobile verified end-to-end on `jameel@gmail.com` catalog (390x844 viewport): chip visible beside name on both idle rows and rows with +/- controls (Brinjal Bharta, Cabbage, Cauliflower, Coriander multi-pack, Curry Leaves, ...). 45 chips on the first scroll.
- **Order Variant separation: retailers order 'the pack', admins procure 'the weight grade' (Feb 2026)**:
  - Problem: every actual weight grade dispatched (`400-450 gm`, `450-500 gm`, `500+ gm`, `Pieces of 500 gm`) created its own line in Auto Indent, forecasts and order screens. Retailers saw raw QC labels instead of a stable 'order pack' (`500 gm`). Each product fragmented into multiple noisy rows.
  - Fix (end-to-end, three layers):
    1. **Data model (`models.py`)**: new `OrderVariant` model + `products.order_variants: List[OrderVariant]` + `products.order_variant_rollup_overrides: Dict[packaging_id, order_variant_id]`. `source: 'backfill'|'manual'` for audit.
    2. **Rollup helper (`utils/order_variant_rollup.py`)**: deterministic cascade — manual override → nearest-weight match (via `resolve_variant_weight`) → packet-ness fallback → first order variant. Only genuinely same-size grades collapse; `500 gm` and `1000 gm` NEVER merge.
    3. **Forecasting (`forecasting/service.py`)**: rolled each product's actual-variant splits up to its Order Variants before emitting lines. One row per `(product_id, order_variant_id)`. Products without history still emit a baseline line per OV; manually-added OVs within last 7 days surface with `quantity=0` + `fresh_variant: True`.
  - Backfill (`scripts/backfill_order_variants.py`): dry-run first, then applied to **115 products** (all time dispatch history). For each: dominant-by-qty actual variant → one `OrderVariant` seeded (`weight_gm` resolved from catalogue; `is_packet=True` whenever ANY past dispatch label contained 'packet'/'pkt'). Products without history (15) kept legacy behaviour.
  - Admin UI (`pages/admin/Products.js`): new blue "Order Variants" editor inside product-edit dialog — add/edit/delete rows (name, weight_gm, is_packet), 'auto' chip on backfilled rows. Round-trips cleanly via existing `/api/products/{id}` PUT.
  - Acceptance test (Welcome Mart Mhalunge → `/api/order-suggestions/{rid}?target_date=2026-10-18`):
    - 36 total rows, **one row per product**
    - Apple → single `500 gm` row (actual history: `500+ gm`, `450-500 gm`, `400-450 gm`, `500 gm`, `450-500` — all collapsed)
    - Elaichi Banana → single `500 gm` row (actual history: `500+ gm`, `500 gm`, `Half Dozen` — all collapsed)
    - Zero raw 'packet'/`+ gm` labels leaking into the UI
    - Multi-OV demonstrated by temporarily adding 50 gm OV to Coriander → 2 rows (`100 gm` qty=10, `50 gm` qty=0 fresh=True), reverted after test
  - Dispatch / invoice / P&L records untouched (user requirement). Actual weight grade is still picked at dispatch time via existing flows.
  - Tests: 6 new `test_order_variant_rollup.py` + 45 pre-existing variant/allocation tests, **all 51 passing**.
- **Auto-allocation rewritten: unit-by-unit two-pass, planned stock never wasted (Feb 2026)**:
  - Problem: the old `_run_auto_allocation` allocated at the TOTAL-pool level and then split per retailer at the end. If a retailer's requested size was out of stock, their unfilled qty stranded even when other sizes had surplus. Leftover planned stock could sit un-allocated.
  - Rewrite (`routes/dispatch_planning.py :: _run_auto_allocation`):
    - **PASS 1 (ordered sizes)** - unit-by-unit through Steps 1-3. Each unit may only come from a size the retailer can actually take:
      - (a) weight-size order lines → only that exact matched stock key
      - (b) unit-type (`Pieces`/`Packets`, `unit_piece`/`unit_packet`) or blank-size lines → flexible, any size; prefer a key they already have stock on, else the key with most stock
      - (c) multi-size retailer → each unit goes to the ordered size with the most still-unfilled qty; Step-3 extras only come from the retailer's ordered sizes
    - **PASS 2 (leftover sweep)** - if any stock still remains:
      - First fill retailers still below their full indent (any size, prefer size they already have, else max stock), lowest rejection first
      - Then round-robin the rest 1 unit at a time, lowest rejection first, until every planned unit is allocated. Only retailers who ordered this product receive anything.
    - MRP on each emitted row is the MRP of the size actually given (so Pass-2 cross-variant rows pick up the leftover variant's own MRP, not the retailer's ordered variant's). Rows with 0 allocation still emit a single placeholder row (preserves current frontend grid behaviour); zero-indent retailers excluded.
  - Endpoint, request/response, and everything outside `_run_auto_allocation` untouched. No frontend or data-model changes.
  - Tests: 6 pre-existing tests that assumed leftover stock stays un-allocated were updated per the brief (`test_variant_indent_mismatch_no_spillover`; the 3 tests in `test_variant_split_no_unordered_spillover.py`; `test_auto_allocation_matches_near_identical_variant_names` and `test_auto_allocation_still_strands_truly_unmatchable_variants`). All 45 variant / allocation / normalization / weight-resolution tests pass green.
- **Variant reconciliation now matches on actual weight, not label text (Feb 2026)**:
  - Problem: the previous normaliser merged labels by text form - which risked collapsing visually similar but semantically different sizes. PO call: match MUST be on the actual size (grams) resolved from the catalogue; 500gm and 1000gm must NEVER collide; labels like 'Pieces'/'Packets' must resolve via `retailer_catalogue.purchase_weight_variant` to a real weight.
  - Fix - shared resolver + swap-in cascade:
    1. New `backend/utils/variant_weight.py :: resolve_variant_weight(name, variant_id, product_id, packagings_by_id, retailer_catalogue_entry)` with explicit cascade: variant_id→packaging weight, then unit variant→catalogue weight, then normalised name→packaging weight, then parsed `<n> gm|kg|ml|l` from the label, else `unresolved`. Returns `(weight_gm, source)`.
    2. Mirror JS resolver at `frontend/src/utils/variantWeight.js` (same cascade, same output).
    3. `routes/dispatch_planning.py :: _match_variant_in_stock` picks up an optional `packagings_by_id` + `retailer_catalogue_entry` and uses weight equality as the strongest fallback (exact id → exact lowercase name → weight → normalised text).
    4. `pages/admin/RetailerOrders.js` dispatch overlay builds a per-call `packagingsById` map and a retailer-scoped `getRetailerCatalogueEntry(product_id)`. Match key for the plan-line dedupe and the single/multi-indent reconciliation becomes `w:<rounded_weight>` when resolvable, else `n:<normalized_text>`. Same-weight labels across text, unit, and catalogue variants merge; 500gm/1000gm never collide.
  - Dry-run repair script `backend/scripts/repair_variant_label_mismatches.py` scans `qc_packaging` and reports:
    - Rows where the label's parsed weight disagrees with `weight_gm` (ranges like `'450-500 gm'` are detected and treated as valid when `weight_gm` lies in-range).
    - Rows with blank names + a canonical suggestion derived from `weight_gm`.
    - Rows with pure-text names AND zero weight (truly unparseable).
    - Current scan: 1 real mismatch out of 68 rows (id `e1f49ca9…` has `name='3 Kg' / weight_gm=3`), 0 blank, 0 unparseable, 67 clean. DRY-RUN only - no writes. Per PO call, historical `retailer_indents`/`dispatch_plans` are intentionally untouched - the resolver fixes them at match time.
  - Tests: 16 new backend cases in `test_variant_weight_resolution.py` (cascade + 500↔1000 never-collide + unit-via-catalogue + exact-id-still-wins), 16 new JS cases in `__tests__/variantWeight.test.cjs`. All 45 backend + 34 JS tests green. Normalizer / allocation / overlay-flow suites unchanged and still passing.
- **Dispatch pop-up: plan↔order variant reconciliation + stranded-plan warnings (Feb 2026)**:
  - Problem: in `admin/retailer-orders -> Dispatch` the planned quantity attached to a retailer's order only when the product id AND the raw (lowercase) variant string matched. Any size drift (`'Pieces'` vs `'500+ gm'`, blank size, `'500 gm'` vs `'500+ gm'`) caused the plan line to vanish silently for multi-indent-line retailers. Staff couldn't dispatch the planned qty and had no visible signal.
  - Fix - all three layers:
    1. New JS normaliser `frontend/src/utils/variantKey.js`, bit-for-bit port of `backend/utils/variant_key.py` (same 32 cases pass in both). The exact id / exact lowercase match stays as the primary paths; the normalised key is only a fallback.
    2. `pages/admin/RetailerOrders.js :: openDispatchModal` rewrote the overlay:
       - Plan-line dedupe now keys on `normalizeVariantKey(variant) + mrp` so legacy duplicates (`'500 gm'` vs `'500+ gm'`) collapse before matching.
       - **Single indent line for product**: emit all plan lines against it (indent_qty on the first). If plan's normalised variant key differs from the indent's (unit-vs-weight, blank), set `plan_reconciled: true` so UI shows a small blue "variant from plan" chip.
       - **Multiple indent lines for product**: match each plan line to the right indent line by normalised key. Unmatched plan lines are APPENDED after the main flatMap as **stranded sub-rows** with `plan_stranded: true` (indent_qty=0, orange row background, `⚠ NO MATCHING ORDER` chip) so staff can still dispatch them.
       - **Plan has product the retailer didn't order**: per PO call, no sub-row is created, but a persistent toast fires naming the first 3 affected products so stranded plan is never silent.
    3. Dispatch modal row renderer: added two tiny chips next to the product name, driven off the above flags. `data-testid` on each (`stranded-plan-chip-{idx}`, `plan-reconciled-chip-{idx}`).
  - Tests: node-based regression harness at `frontend/src/__tests__/dispatchOverlay.test.cjs` with 18 assertions across 6 scenarios (same-key, unit-vs-weight, blank-variant, multi-indent partial match, multi-indent no match, plan with un-ordered product). All green. Backend's 29 variant / allocation tests still pass.
  - UX: all three visual signals (`⚠ UNALLOCATED` chip on the Dispatch Planning grid, `⚠ NO MATCHING ORDER` chip inside the pop-up, and the toast for un-ordered plan products) stack so stranded stock is now impossible to miss.
- **Dispatch Planning: variant-size matching now tolerates near-identical names + duplicate-packaging guard (Feb 2026)**:
  - Problem: pool-stock↔retailer-order variant matching was pure exact-key (`variant_id` then lowercase name). Any surface drift — `'500 gm'` vs `'500+ gm'` vs `'500gm'` vs free-text like `'Pieces of 500+ gm'` / `'Packets of 100+ gm'` — silently dropped to zero allocation and stranded stock. The qc_packaging list was also accumulating duplicates for the same semantic size.
  - Fix (three layers, exact-id match stays as the primary path everywhere):
    1. New shared normaliser at `backend/utils/variant_key.py` with 32 unit-tested cases: lowercase → trim → collapse whitespace → strip free-text prefixes (`pieces of`, `packets of`, `pack of`, `box of`, `bunch of`, `carton of`, `bag of`, `pkt of`, `pcs of`) → canonicalise unit tokens (`grams`/`gm`/`g` → `gm`, `kilograms`/`kgs`/`kg` → `kg`, `pieces`/`pcs` → `pc`, `litres`/`l` → `l`, etc) → drop the `+` suffix (per PO call, `500gm` == `500+gm`) → remove space between number and unit. Preserves range forms (`240-260 gm` → `240-260gm`). Display names stay untouched.
    2. `routes/dispatch_planning.py :: _match_variant_in_stock` now runs three-tier match: exact `variant_id`, then exact lowercase name (fast path for clean data), then normalised-key fallback. Retailer-level distribution untouched.
    3. `routes/products_packaging.py :: create_qc_packaging` adds a near-duplicate guard — normalise incoming name against every existing packaging; on a hit it returns **HTTP 409** with `{code: NEAR_DUPLICATE_PACKAGING, existing: {...}, normalized_key}` so the UI can prompt. Re-POSTing with `?force=true` creates anyway (soft-warn pattern per PO choice).
  - Frontend changes:
    - `pages/admin/Products.js` and `pages/admin/QuickCommerce.js` catch the 409, show a `window.confirm` listing the existing variant name, and retry with `force=true` only on confirm.
    - `components/DispatchPlanning.jsx` adds a `⚠ UNALLOCATED` orange chip beside any retailer's name whose `indent_qty > 0` but total `planned_qty == 0` after auto-allocate — stranded stock is now visually obvious at the exact row the admin needs to intervene on. `data-testid="stranded-chip-{retailer_id}"`.
  - Tests: `tests/test_variant_key_normalization.py` (13 new cases — 7 normaliser clusters, 4 match-function paths, 2 end-to-end `_run_auto_allocation` scenarios: ensures near-identical names match AND genuinely-different sizes stay stranded without silently spilling onto another variant). All 29 variant / allocation / 50pct tests still green.
  - Verified via curl: POST `/api/qc-packaging?name=Pieces of 500+ gm` → 409 with existing `'500+ gm'` match; POST with `&force=true` → 200 and creates (cleaned up).
  - Historical data cleanup: skipped per PO call — guard only applies to new creates; existing dispatch flows now resolve the drifted names at match time so historical data benefits automatically.
- **Fixed Expenses: Record Payment modal now captures Payroll Period + Payment Date (Feb 2026)**:
  - Problem: the Fixed Expenses salary payment popup only had Amount / Payment Mode / Reference, so there was no way to override the payroll month or the actual disbursement date — payments were implicitly stamped with the page's From/To and today's date without any UI control.
  - Fix in `pages/admin/FixedExpenses.js`:
    1. Added three new state vars: `paymentPeriodFrom`, `paymentPeriodTo`, `paymentDate`.
    2. `openPaymentModal` now seeds the period from `payrollDateFrom`/`payrollDateTo` (same month the admin is viewing) and `paymentDate` defaults to today.
    3. Rebuilt the "Record Payment" dialog to match Labour Costs — amber-highlighted "Payroll Period (this payment is FOR)" block with From/To date inputs, a dedicated "Payment Date" field, plus the existing Amount, Payment Mode, Reference/Notes.
    4. `handleRecordPayment` validates all three dates and sends them in the POST body (keys: `period_from`, `period_to`, `payment_date`).
  - Backend untouched — `POST /api/employee-payments` in `routes/attendance.py` already accepted these three fields. Verified end-to-end via curl: payment persisted with the exact `payment_date=2026-09-15`, `period_from=2026-09-01`, `period_to=2026-09-30` the UI sent.
  - No backfill of historical payments; existing records keep whatever date they were originally saved with.
- **Dispatch Planning: surplus never spills onto an unordered variant (Feb 2026)**:
  - Repro: a retailer who ordered only Tomato 500+ gm was getting a Tomato 1000+ gm line emitted at `indent_qty=0, planned_qty=K` whenever their requested variant ran out mid-walk. In the grid it showed as a phantom zero-order row and inflated variant totals.
  - Fix in `routes/dispatch_planning.py` `_run_auto_allocation`:
    1. Removed the "shortfall spillover" block that dumped leftover qty onto whatever variant still had stock after `_split_alloc_across_variants` under-served. The under-serve path now simply leaves the retailer short on their own requested variants - no new rows invented.
    2. Added a short-circuit so when a retailer DID specify `variant_indents` but none of their requested variants matched any pool stock, we skip them entirely instead of falling through to Rule 2 (which would pick any variant). Rule 2 (legacy any-variant assignment) now only fires for retailers that never specified a variant breakdown at all.
  - Retailer-level proportional surplus distribution is untouched - the fix is purely at the variant-split step.
  - Updated `test_variant_indent_mismatch_spills_over` to `..._no_spillover` to assert the new behaviour (retailer gets 0, no phantom line). Added 3 new regression tests at `tests/test_variant_split_no_unordered_spillover.py`:
    - shortfall doesn't spill onto unordered variant
    - retailer-level distribution still proportional
    - multi-variant retailer shortfall only touches ordered variants
  - All 16 variant-allocation tests pass (3 new + 7 existing variant-specific + 6 50pct).
- **Catalogue-disabled products: centralized exclusion across every indent-creation entry point (Feb 2026)**:
  - Problem: `show_on_portal = False` was only enforced on the sales-based forecasting path. Field team manual indents and plan-based / auto-plan generation could still write hidden products (the flower SKUs leaked into Oct 12 indents).
  - Fix: moved the exclusion into a shared helper at `backend/utils/catalogue.py` with two functions - `get_disabled_catalogue_product_ids(db)` and `filter_disabled_catalogue_items(db, items)`. Every indent-creation entry point now calls the filter immediately before `insert_one`:
    - `forecasting/service.py` (sales-based): kept its local alias so the existing engine code is untouched, but it now imports from the shared module.
    - `routes/field_team.py` (`create_indent_for_retailer`): filters `resolved_items` after variant resolution.
    - `routes/retail_plans.py` (`generate_orders_from_plans`, covers both manual plan generation and the scheduled auto-plan run): filters the built item list and skips creating the indent if nothing survives.
  - One-time cleanup for Oct 12 indents: shipped TWO ways so the user can pick whichever is easier on prod:
    1. `backend/scripts/cleanup_disabled_from_oct12.py` - CLI script with `--apply` flag; defaults to dry-run; idempotent. Appends a `revision_history` entry with reason `catalogue_disabled_cleanup` and the full list of removed product ids/names.
    2. `POST /api/admin/cleanup-disabled-from-oct12?apply_changes=true` - admin-only endpoint that returns a dry-run summary when called without the flag, and performs the same cleanup when called with it.
  - Verified end-to-end on preview: seeded a test Oct 12 indent with 2 disabled + 1 enabled item. Dry run flagged `2/3 to drop`. Apply left exactly `Beetroot` (the enabled item). Re-run reported `Nothing to clean up`. Admin endpoint returns the same shape as the CLI.
- **Stickers & MRP: resilient variant resolver (Feb 2026)**:
  - The two copies of `resolveVariant` in Stickers & MRP (admin RetailerOrders.js) were giving up and showing "Unknown Variant" even when the order line carried a perfectly good readable name, and were failing on IDs that only differed by case or trailing whitespace.
  - Fix in `pages/admin/RetailerOrders.js` (both copies, kept in sync via replace_all + an individual edit for the slightly different header on the first copy):
    1. Added a `packagingIdNormToId` map (trimmed + lowercased id -> canonical id) so case/whitespace drift on the id still resolves.
    2. When the id doesn't resolve, fall through to a readable-name match on `packagingNameToId` even if an id was supplied.
    3. If nothing matches but the order has a human-readable `variant_name`, display THAT instead of "Unknown Variant". Only when both id and name are empty/UUIDs do we fall to "Default".
    4. Backend `/api/qc-packaging` limit raised from 100 to 2000 in `routes/products_packaging.py` so the full packaging list is always loaded (preview has 68, prod can grow).
  - Verified via node unit test on the resolver (11/11 cases pass): exact id hit, case-insensitive id, whitespace id, bad id with valid name, bad id + unknown name, empty inputs, id-only, name-only, unit_piece special, bad id with no name.
- **Retailer portal: 100% upfront retailers see gross invoice amounts (Feb 2026)**:
  - Problem: for retailers on 100% upfront collection, rejections are reconciled via separate credit notes - the invoice itself must show gross supplied figures and match the admin invoice. But the retailer portal invoice PDF and the expandable line-item table were deducting rejections per line (`billableQty = supplied - rejected`), so a Puneri Fresh Mart invoice with gross 1523 + 1985 rejections was showing negative totals.
  - Fix in `pages/retailer/Dashboard.js`:
    - Expandable line-item table: `billableQty = isUpfront100 ? supplied : (supplied - rejected)`. The TOTAL row and Sub Total also follow this rule. The red-row tint only fires for non-upfront retailers.
    - PDF generator (`downloadInvoicePDF`): added `isUpfront100` check and rebuilt `pdfCommissionAmount`, `pdfNetPayable`, `pdfFinalPayable` from `gross_value` for this cohort (backend still stores `net_payable = gross - rejection - commission` which is wrong for 100% upfront). Sub Total, Commission, Invoice Amount, FINAL PAYABLE, Balance, and PENDING lines all consume the rebuilt values.
  - Non-upfront retailers: untouched. The ternary short-circuits to the original behaviour.
  - Verified live with Puneri Fresh Mart (`puneri@gmail.com`, 100% upfront). My Orders -> Invoiced -> PUN-INV-28MAY2026-001: GROSS 1523, COMMISSION -228.45, RECEIVABLE 1294.55, TOTAL row 70/70/-/1523. All 20 line items show Supplied == Billable. Matches the Statement ledger's INV debit of 1294.55 exactly. 0 mismatches across 20 rows.
- **Field Team Record Rejection: show fully-rejected supply dates (Feb 2026)**:
  - Field team's Record Rejection modal (Step 3 - Date Selection) was hiding supply dates where the entire supplied qty had already been rejected. Admin's equivalent screen shows those dates, so a field team user doing a follow-up walk at the retailer had no visibility that the date existed in the first place.
  - Fix: removed the `.filter(row => row.available_qty > 0)` tail from `recordRejectionAvailableDates` in `pages/field_team/Dashboard.js`. Field team now sees the same list of dates as admin. The `max={maxAllowed}` constraint on the New Qty input still prevents entering additional qty on fully-rejected rows.
  - Also fixed an unrelated-but-blocking 500 on `/api/field-team/retailer/{id}-rejections`: `attach_credit_notes_to_rejections` crashed on legacy string entries in `adjusted_in_invoices` (data drift). Added an `isinstance(adj, dict)` guard so bad rows are skipped instead of exploding the request.
  - Verified live: inserted a test rejection to fully reject one Sep 10 date for Coriander at Tamanna Mart, confirmed the row now renders with Supplied 14 / Existing Rej 14 (red). Cleaned up the test row after verification.
- **COGS: added Purchase Qty column + full-column Excel export (Feb 2026)**:
  - Added a new "Purchase Qty" column to the COGS snapshot table on the admin Dashboard, positioned right after "Dispatched Qty" as requested. Values are sourced LIVE from the `procurements` collection for the target date (not from `daily_cogs.today_qty`, which only has data for one-shot-backfill dates and stays 0 for current days), converted to kg by handling the `unit` + `unit_size` fields (Kg stays as-is; Bunch/Piece/etc. are multiplied by `unit_size_g / 1000`).
  - Backend `routes/cogs_snapshot.py` now ships a `purchase_qty` field per product in the `/api/cogs/snapshot?date=...` response.
  - Updated the "Export Excel" output on the same tab to carry ALL on-screen columns: S No, Item Name, Purchase Price, Sales Price, Dispatched Qty, Purchase Qty, Min Wholesale Qty, Unit, SP/CP Multiplier, Thin Margin (Yes/blank), Last Updated. Column widths updated to match. Export is per-day across the chosen From/To range and still splits into All / QC / Retail sheets.
  - Verified via curl on preview Sep 25: 38 products with non-zero `purchase_qty` returned. Top rows match procurement entries (Tomato Hybrid 107.5 kg, Palak 104.96 kg, Coriander 87.98 kg from 225 bunches x 391g).
  - Verified via Playwright: headers read `S No / Item Name / Purchase Price / Sales Price / Dispatched Qty / Purchase Qty / Min Wholesale Qty / Unit / SP/CP Multiplier / Last Updated`; 26 of 37 rows show populated purchase qty values.
- **Invoices: whole-rupee display at the final step (Feb 2026)**:
  - Admin asked for Receivable / Paid / Pending on the invoice list and the FINAL PAYABLE line on the printed invoice to show whole rupees (0.5 rounds up). Rule: round at the LAST step only; keep per-item amounts, gross, commission, and CN deductions at 2dp so the arithmetic trail stays visible.
  - Added `formatCurrencyWhole()` helper in `RetailerOrders.js` (uses `Math.round` which is half-up for positives → 1452.4 to 1452, 1452.5 to 1453, 1452.7 to 1453).
  - Applied at 5 display sites: the invoice table's Receivable, Paid, Pending, and Excess columns, and the printed invoice PDF's "Invoice Amount" + "FINAL PAYABLE" headlines + "Total Amount in words". The strikethrough gross and `- CN` deductions stay 2dp.
  - Verified live via Playwright on preview Sep 25 to 28 (24 rows scanned, 0 with decimals in final columns). E.g. Welcome Supermart invoice reads 3,206 / 0 / 3,206 instead of 3,206.40.
  - Backend DB values untouched; this is a display-only rule.
- **COGS "Thin Margin" flag: inverted predicate (Feb 2026 patch)**:
  - Admin reported the row highlight was firing on the wrong rows after prod deploy. Original logic flagged `dispatch_qty < min_wholesale_qty AND sp_cp_multiplier < 2.5` (small dispatch at thin margin). Correct business signal is the opposite: a WHOLESALE-sized dispatch at a thin margin, because that is where the absolute cash exposure is large.
  - Fix: single boolean flip in `Dashboard.js` COGS row renderer: `belowFloor = (dispQ || 0) < minWQ` → `wholesaleSized = (dispQ || 0) >= minWQ`. Flag text + tooltip updated to match the new meaning.
  - Verified via Playwright on preview Sep 25 (37 rows): every row's flagged / not-flagged state matches the new predicate (`disp >= min_wholesale_qty AND mult < 2.5`); 0 mismatches.
- **Cashflow Receivables bugfix: Retail Invoices under-counted (Feb 2026)**:
  - Repro: On prod Sep 1 to 30, Receivables Retail Invoices showed Total 2.06L (gross 3.29L inside the drilldown) while actual gross for the month was 6.34L. Nearly half of invoices were silently dropped.
  - Root cause: `Cashflow.js` was calling `GET /api/retailer-invoices?from_date=...&to_date=...`, but the backend endpoint (`routes/retailer_portal.py:5176`) only honours `start_date` / `end_date`. FastAPI silently ignored the unknown params and applied the DEFAULT `limit=200` page. Server returned the 200 most recent invoices by `invoice_date DESC`; frontend then date-filtered client-side, which on busy months left early-period invoices outside the top-200 window (verified on preview: 363 Sep invoices exist, top-200 only spans Sep 10 to Sep 28).
  - Fix: single-line change in `Cashflow.js` to use the correct param names and bump the page size to cover any realistic month: `` `/api/retailer-invoices?start_date=${fromDate}&end_date=${toDate}&page_size=5000` ``. No backend changes.
  - Verified on preview via curl (200 rows / 2.75L buggy → 363 rows / 4.84L fixed) and via Playwright: Receivables card now reads 7.04L (Retail 4.84L + QC 2.20L); the Retail Invoices modal shows Total Invoice 7.41L, Commission −1.19L, Credit Note −1.28L, Final Receivable 4.84L, and per-retailer rows show correct invoice counts.
  - Side issue uncovered: preview `labours` collection had 25 rows whose `salary_history` was stored as a stringified list (data drift). `/api/labour-costs/summary` crashed with `AttributeError: 'str' object has no attribute 'get'` whenever the Cashflow date window overlapped Sep 16 onward. Healed in preview DB only (ast.literal_eval → list[dict]). Prod data appears intact per user's successful Payables load.
  - **Next step for prod**: this fix needs a deploy to show on `harvest-hub-384.emergent.host`.
- **Products tab: named-staff allowlist (Feb 2026)**:
  - Business rule: Products tab is admin-only, with ONE named exception (Shradha Salunke, email `samrathsalunke2@gmail.com`). No other staff can see or edit Products / Units / Categories / Product Types / QC Packaging.
  - Centralized the check: added `PRODUCTS_STAFF_ALLOWLIST` + `can_edit_products(user)` helpers in both `backend/dependencies.py` and `frontend/src/utils/auth.js` so the list lives in exactly two mirrored places.
  - Frontend sidebar (`Sidebar.js`): the Products link is appended to `staffLinks` only when `canEditProducts(user)` is true, so Shradha sees it in the same top-of-sidebar position as admins.
  - Frontend router (`App.js`): `ProtectedRoute` now accepts an optional `check(user)` predicate run after `allowedRoles`. The `/admin/products` route uses `check={canEditProducts}` so other staff deep-linking to `/admin/products` are redirected to their default page.
  - Backend: `products_packaging.py` is the live router (not `products.py`, which is dead code but was updated for consistency). All 10 UI-driven write endpoints (`POST/PUT /products`, `DELETE /products/{id}`, `/products/delete-image`, `POST/PUT /units`, `POST/PUT /product-categories`, `POST/PUT /product-types`, `POST/PUT/DELETE /qc-packaging`, `POST /products/upload-image`) now call `can_edit_products` instead of `role in [admin, staff]`. Destructive maintenance endpoints (bulk-update-storage, migrate-to-cloud, sync-weights, delete-with-replacement, etc.) stay admin-only.
  - Verified via curl: admin + Shradha get 200 on edit/delete; Vanita gets 403 on every write but still 200 on `GET /products` (catalogue read is open). Verified via Playwright: Shradha sees Products link + full page; Vanita has no link in sidebar and `/admin/products` deep-link redirects to `/admin/stock-status`.
- **Cashflow Net card: reactive to lens selections (Feb 2026)**:
  - Net Cashflow headline now mirrors whichever lens the admin picks on each of the two sibling cards. On page load both lenses are `total`, so the headline shows `Total Receivables − Total Payables` (the full-exposure view admin asked for).
  - Switching the Payables lens to Paid/Unpaid or the Receivables lens to Received/Pending instantly updates the Net Cashflow value AND its sub-label (e.g. "Received Receivables − Paid Payables"), keeping all three cards in sync without a dedicated toggle on the Net card.
  - Code: replaced the hard-coded `pending - pending` formula in `Cashflow.js` with `receivablesHeadline - payablesHeadline` so the number tracks the lens headlines directly. Added `data-testid="cashflow-net-headline"` and `cashflow-net-formula` for test coverage.
  - Verified live via screenshot script: at Default/Paid-Total/Paid-Received/Unpaid-Pending the formula label flips exactly as expected (Total→Paid→Received→Pending wording).
- **Cashflow Payables/Receivables: Total/Paid/Unpaid lens tabs (Feb 2026)**:
  - Previous build showed only the "pending" portion on each card ("To Pay" and "To Receive"), hiding what was actually paid/received for the period. Admin now sees the original full exposure by default and can switch lenses inline.
  - Payables card: added Total | Paid | Unpaid tabs. Default = Total. The right-corner status chip and all 4 sub-rows (Procurement / Variable Expenses / Fixed Expenses / Labour Costs) update when the lens changes. Labour special-cases: counts as `total` under both Total and Paid, and as `total` under Unpaid too (preserves prior "To Pay" meaning that labour is a daily cash obligation).
  - Receivables card: added Total | Received | Pending tabs. Default = Total. Right-corner chip and 2 sub-rows (Retail Invoices / QC Ninjacart) update per lens.
  - Verified live on admin cashflow page: default view shows "Total" badge on both cards; clicking Paid/Unpaid/Received/Pending flips the badge, the sub-row amounts, and the headline accordingly.
- **Auto Indent: "Adjust Closing" is now opt-in (Feb 2026)**:
  - Previous build subtracted the previous day's closing inventory from the forecasted qty on every auto-indent run. Admin reported this was too aggressive as a default. Now the subtraction is gated behind a new "Adjust Closing" checkbox on the Auto Indent Creation modal, OFF by default.
  - Backend: `generate_auto_indent_for_retailer` and `_generate_auto_indent_v2` now take an `adjust_closing: bool = False` kwarg. Both `/api/admin/generate-auto-indent` routes (admin.py + retailer_portal.py duplicate) accept and forward the flag. When False, the forecast is written verbatim with `closing_offset_summary={applied: False, requested: False}` for audit; when True, the full offset logic runs as before (split-across-variants + floor at 0 + drop-zero + remarks fragment).
  - Frontend: `autoIndentAdjustClosing` state (default False) + checkbox in the modal only visible for the `sales` basis (the `plan` basis already subtracts closing). The purple summary bubble updates when ticked to call out "Closing inventory from the previous day will be subtracted from the forecasted qty."
  - Verified live on Jai Bhawani Oct 5 generation: with checkbox OFF -> Onion 500gm=10, 1000gm=3 (raw forecast); with checkbox ON and 50-unit Onion closing seeded on Oct 4 -> both Onion lines floor to 0 and drop, remarks reads "closing offset -13 units across 1 products (from 2026-10-04)".
- **Tickets: By Category grouped view with collapsible sections (Feb 2026)**:
  - Added a view-mode toggle on the Tickets list (`By Category` default / `Flat` old behavior). Choice is persisted in localStorage so each user keeps the view they prefer.
  - Grouped view clubs tickets by `category` (Quality / Invoicing / Field Visit / General / etc) into collapsible sections. Collapsed by default; clicking a category header toggles it. Expand all / Collapse all controls are available.
  - Each category header shows ticket count plus per-status chips (red "N overdue", blue "N open", green "N done") so admins triage the backlog without expanding.
  - Categories are sorted by overdue count first, then open+in_progress+blocked, then alphabetical, so the most actionable work floats to the top.
  - Inside each expanded section the current ticket row renderer is reused unchanged (same testids, same click-to-detail, same "To me" / "By me" chips).
  - Verified live on admin tickets page (7 tickets, 3 categories): default shows 3 collapsed rows (QA Test Category 1 / General 4 / Field Visit 2); expanding QA Test Category reveals its 1 ticket; Flat toggle reverts to the 7-row chronological list.
- **Admin Closing Inventory bugfix + modal polish (Feb 2026)**:
  - **Bug 1 - closing column was always 0**: The admin matrix uses variant-level row keys (`${pid}_${variantId}`), but the Field Team save path stores one combined row per product with `variant_id=""`. Loader keyed those rows as `${pid}_default` so every per-variant row lookup missed and the admin saw zeros even though the bottom "N items recorded" counter was correct. Fix: in `loadStockClosingData`, hoist each product-level closing onto the FIRST catalogue variant row for that product and delete the `_default` entry. A later admin save then persists against the real variant_id (no double counts).
  - **Bug 2 - zones in Today/Yesterday modal were always open**: With 60+ retailers across 5 zones the modal was a long scroll. Zones now collapse by default; clicking the zone header toggles that section open with a chevron. Searching auto-expands all matching zones.
  - Verified: loader simulation on Jai Bhawani Oct 3 produces variant-keyed closings 14.25 (Apple Royal Gala) and 20.0 (Baby Corn) that match row keys. Modal screenshot shows all 5 zones collapsed on open; clicking Pune East 1 expands only that section with 14 rows.
- **Credit balance standardization: one live-derived formula everywhere (Feb 2026)**:
  - `GET /retailer-credit-notes/pending/{retailer_id}` now returns CNs where `amount - adjusted_amount > 0` with no status filter and sums the same residual (previously filtered to status=pending/partial and summed stored `pending_amount`, which drifted whenever stored values went stale). The returned CNs overlay the live residual onto `pending_amount` so existing UI code keeps working.
  - Admin `RetailerOrders.js` (`totalPendingCredit`): removed the `status === 'pending'/'partial'` gate, switched to `sum(amount - adjusted_amount)` across CNs with residual > 0.
  - "Pending credit available" headline is now driven by a NEW non-date-windowed loader `loadCreditNotesForTotal` -> `creditNotesForTotal` state. The main CN list loader kicks the total loader in parallel so every mutation path refreshes both. Prevents the ~3-day date window from silently clamping the headline.
  - `POST /retailer-credit-notes/fix-sync-issues` extended with a second pass that rewrites `retailer_credit_notes.pending_amount` and `.status` to match the live residual. Protects `voided`/`cancelled`/`refunded` which are explicit admin states. Pre-existing endpoint bug (string-vs-list legacy adjustments field) hardened at the same time.
  - Reconciliation run across the preview DB: 2 zero-amount CNs flipped `pending -> adjusted`; no invoice-side fixes needed. Both `/summary/{id}` and `/pending/{id}` now agree dollar-for-dollar (verified on a retailer carrying Rs 3000.50 pending across 39 CNs).
  - Regression: `/app/backend/tests/test_credit_note_pending_formula.py` -> 5 pytest cases: summary vs pending equality, residual-only filtering, no status gate, idempotency, voided-status preservation. All pass.
- **Admin Closing Inventory: Today/Yesterday toggle + grouped by zone (Feb 2026)**:
  - Modal now has a Today / Yesterday toggle. Today keeps the existing live summary; Yesterday is lazy-loaded on first click, so no extra request if the admin never opens it.
  - Retailers are grouped by zone (Pune East / East 1 / East 2 / South / West / Unassigned) with each zone shown as its own block carrying a "X/Y recorded" chip (emerald when complete, amber partial, gray none). Within each zone, recorded retailers pin at the top with the item count, pending retailers follow in alphabetical order. Zone order is a fixed city-ring layout for muscle memory.
  - Yesterday rows show a "View" button (read-only intent) instead of "Record" since the Field Team closing endpoint rejects non-today dates. Clicking still seeds Select Retailer + the correct date into the lower selector so admins can inspect the exact snapshot.
  - Backend: `GET /api/retailer-closing-inventory/today-summary` now accepts an optional `date` query (defaults to today) and returns each retailer's `zone` via one batched Mongo query. FT dashboard untouched (it ignores `zone` and still filters client-side by assigned retailers).
- **Forecasting: subtract previous day's closing inventory from auto-indent (Feb 2026)**:
  - `_generate_auto_indent_v2` in `/app/backend/forecasting/service.py` now subtracts the retailer's `retailer_closing_inventory` on `target_date - 1` from the forecasted quantities BEFORE the indent is written. Prevents over-supplying products the shop still has in stock.
  - Split logic (`_split_closing_across_variants`): the closing table stores one combined number per product, but a forecast can have several variants for the same product (e.g. Onion 500gm + 1000gm). The combined number is split as evenly as possible across the forecasted variants; when the division is uneven, the +1 bonus goes to the SMALLER packs first. Weightless rows (piece/packet) always sort to the end. Explicit user spec: closing 7 across {500gm, 1000gm} -> 4 to 500gm, 3 to 1000gm.
  - Floors at 0 (never negative). Items whose quantity drops to 0 are removed from the indent. If every item ends up at 0, the generator returns success=False with the message "nothing remains to indent today - the retailer already has sufficient stock".
  - Fractional closings (0.5kg leaf veg) floor to 0 whole units so we never under-supply.
  - The resulting indent carries `closing_offset_summary` (prev_date, offset_products, offset_qty) plus per-item `pre_offset_quantity` / `closing_offset_applied` for full audit transparency, and the `remarks` string gets a human-readable "closing offset -N units across M products (from YYYY-MM-DD)" fragment.
  - Regression: `/app/backend/tests/test_closing_inventory_offset.py` -> 16 pytest cases covering the split logic (1/2/3 variants, odd/even, weightless, range labels) and the async offset flow (noop, single variant, exact user spec, floor-at-zero, untouched products, fractional closing, prev-date query). All pass.
  - Verified live on Jai Bhawani Oct 4 generation: seeded closing 7 for Onion on Oct 3, regenerated the auto-indent -> 500gm went 10 -> 6, 1000gm went 3 -> 0 (dropped), remarks read "closing offset -11 units across 3 products".
- **Admin Closing Inventory: compact summary chip + modal (Feb 2026)**:
  - Replaced the big 2/3/4-column retailer grid (which was fine for 10 retailers but overwhelming at 60+) with a single compact chip "Today's Closing: X/Y · click to view" sitting above the Select Retailer / Date / Load selector. Chip is color-coded (emerald all done, amber partial, gray none) and shows a loading hint while fetching.
  - Clicking the chip opens a 2xl modal with (a) a search bar, (b) recorded retailers sorted to the top with a green badge and item count, (c) pending retailers below with an amber badge, and (d) a per-row action button (View / Edit for recorded, Record for pending). Picking any row seeds Select Retailer + today's date and triggers Load - preserving the original selector workflow.
  - Backend: `GET /api/retailer-closing-inventory/today-summary` now scopes the denominator to active retailers who have EVER received at least one dispatch (previously only today's dispatch/indent, which under-counted). Added a batched name lookup to kill the previous N+1 find_one loop. Field-team dashboard unchanged (it filters client-side to assigned retailers only).
  - Verified live on admin: chip reads "Today's Closing: 3/60", modal lists 60 retailers with the 3 recorded ones (Anjali, Chamunda, Jai Bhawani) pinned at the top; search "jai bhawani" filters to 1.
- **Field Team Closing Inventory: search + category grouping (Feb 2026)**:
  - Products are now grouped by category (Vegetables / Fruits / Exotic / Sprouts / Flowers / Others) with each section collapsible. Sections are collapsed by default so the FT sees a compact overview and can expand only what they want to record. Each header shows product count and a `closed/total` chip (emerald when complete, amber when partial, gray when empty) so progress is visible without expanding.
  - Products inside each category are sorted alphabetically.
  - Search bar at the top of the tab filters by product name across all categories; matching categories auto-expand while a search term is active, and non-matching categories hide. An X icon clears the search; a match count appears next to the controls.
  - Expand all / Collapse all buttons for one-tap control over the whole list.
  - Backend touched: `GET /api/field-team/retailer/{id}/closing-summary` now batch-fetches `products.category` and attaches it per row so the FT UI has what it needs. One extra Mongo query per request; `_id: 0` projection; defaults to "Others" when category is missing.
  - Verified live on Jai Bhawani (61 products): collapsed = 5 category rows, Expand All = 61 visible rows, Collapse All = 0, search "potato" = 2 matches (Potato in Vegetables, Baby Potato in Exotic) and both categories auto-expand.
- **Field Team Closing Inventory: auto-save + historical date view (Feb 2026)**:
  - Removed the "Save Today's Closing" button. Each product row now auto-saves 1 second after the user stops typing on that row, with a per-row status dot (blue spinner while saving, green check on success, red alert icon on error, auto-fades back to idle after 2s). `onBlur` flushes the pending debounce immediately so switching rows never swallows the last keystroke. Backend is still called via POST `/api/field-team/retailer/{id}/record-closing` with a single-product payload so other products stay untouched (relies on the partial-save-safe delete added earlier this session).
  - New date picker in the tab header (`data-testid=ft-closing-date-picker`, `max=today`). When the field team member picks any past date, the tab switches to read-only mode: the amber "Viewing &lt;date&gt; - read only. Only today's closing can be edited." banner appears, inputs are replaced with plain text, no auto-save fires. A "Today" quick-switch button sits beside the picker.
  - Backend touched: none for this change - the existing GET `/api/field-team/retailer/{id}/closing-summary?date=` already accepts any date and the POST already rejects non-today dates for `field_team` role.
  - Verified live on Jai Bhawani: typing "14.25" on Apple - Royal Gala showed the spinner, flipped to the check after save, persisted across reload, and left Baby Corn=20 (saved separately) intact. Switching the date picker to 2026-10-02 locked all 61 rows into read-only with zero editable inputs.
- **Field Team Closing Inventory: product-only combined view + daily tracking (Feb 2026)**:
  - New Field Team UX: a product-level (variants-collapsed) closing inventory table in the retailer dashboard, accessible via (a) the "Closing Inventory" button on each retailer card (deep-link) and (b) a new top-bar "Today's Closings X/Y" button on the FT dashboard that opens a modal listing every assigned retailer with Pending (amber) / Done (emerald) status plus a per-row "Record Now" shortcut.
  - Backend: `GET /api/field-team/retailer/{id}/closing-summary?date=` collapses per-variant rows into one line per product, keeping only products supplied in the last 30 days, and attaches a `variants[]` array per product for the save-time proportional split. `POST /api/field-team/retailer/{id}/record-closing` splits the combined `closing_qty` back across variants proportional to `(opening + received)` inflow; residual rounding goes to the "anchor" (most recently dispatched) variant so per-variant rows sum exactly to the combined value. The today-only guard + verify_retailer_assigned_to_field_team guard are both enforced.
  - Partial-save safe: the save path now `delete_many` filters on `product_id: {$in: payload_ids}` only - a user saving one product no longer wipes the day's other closings (previously the delete was unconditional on retailer+date). Fixed before merging per code-review feedback from the test agent (iter 71).
  - Frontend tab (`FieldTeamClosingInventoryTab.jsx`): one row per product with Opening / Received / Rejection / Closing; active products (any inflow) sorted first, inactives dimmed. `istTodayStr` uses `Intl.DateTimeFormat('en-CA', {timeZone: 'Asia/Kolkata'})` for correctness regardless of host TZ. The combined closing is edited in a single input; the server returns the split so the UI stays in sync.
  - Regression: `/app/backend/tests/test_ft_closing_inventory.py` - 6 pytest cases (login + portfolio + today-summary + closing-summary shape + today-only guard + full save with per-variant sum tolerance). All pass. E2E iter 71: 8/8 feature points verified via Playwright including the counter flip from 2/31 -> 3/31 after save.

  - Bug reported for Ayaz + D Store: the Record Rejection dropdown for Tomato Hybrid showed two rows both labeled "1000+ gm" even though D Store had received 500+ gm dispatches in the last 30 days. Root cause: Dispatch Planning auto-fill wrote the Stickers & MRP default variant name onto `retailer_dispatches.items[].variant_name`, so a dispatch item ended up with `variant_id` pointing to the 500+ gm packaging but `variant_name` snapshotted as "1000+ gm". The dropdown dedupes by `(product_id, variant_id)` and displays `variant_name`, so both variants collapsed under the same label.
  - Fix: added `overlay_canonical_variant_names(dispatches)` in `/app/backend/routes/retailer_portal.py` that batch-fetches every `variant_id` in the response from `qc_packaging` and overwrites each item's `variant_name` with the current canonical name. Wired into `GET /api/retailer-dispatches` and `GET /api/field-team/retailer/{retailer_id}/dispatches` (the two endpoints the rejection modal reads). Historical DB rows are NOT rewritten; the overlay corrects the drift on-the-fly.
  - Regression: `/app/backend/tests/test_dispatch_variant_name_drift.py` seeds a dispatch item with drifted `variant_name="1000+ gm"` pointing to a 500+ gm variant, calls the admin endpoint, and asserts the returned item now reads "500+ gm". PASSES (Feb 2026).
- **Pending Payments popup: count only invoices with real balance (Feb 2026)**:
  - Bug reported for retailer Anjali: the "Pending Payments — By Retailer" modal showed 7 invoices under her name but the Invoices tab showed fewer. Root cause: `GET /api/retailer-invoices/pending-breakdown` counted every doc with `status in [pending, partial]`, even ones already fully covered by payments + credit-note adjustments (`net_payable - paid - total_credit_adjusted <= 0`) but still carrying the stale status. `pending_amount` correctly filtered those out with a post-group `$match > 0.5` but the count kept summing them.
  - Fix: rewrote the aggregation in `/app/backend/routes/retailer_portal.py` to compute `_remaining` per invoice inside `$addFields` and drop rows where `_remaining <= 0.5` BEFORE the `$group`. Both amount and count now line up, using the same set of docs.
  - Verified live: Anjali went from 6 counted (screenshot showed 7 under a slightly different snapshot) down to 2, which matches her true real-balance invoices (241.40 + 711.45 = 952.85).
  - Regression: `/app/backend/tests/test_pending_breakdown_zombie_invoices.py` seeds 3 invoices (2 real-balance + 1 zombie fully covered by CN) and asserts the endpoint returns `pending_invoice_count=2` and `pending_amount=1000`. Passes.
- **Rejection Details modal: categorized, collapsible view (Feb 2026)**:
  - The admin's "Rejection Details" modal (opened from Retailer Orders -> Weekly Rejections chart -> View Details) was a flat table of 100+ products, hard to scan.
  - New behavior: L1 is now grouped by product `category` (Fruits, Exotic, Vegetables, Sprouts, Flowers, Others, Uncategorized) with a nested collapsible for `product_type` (Hard, Semi Hard, Leafy, Other) so Vegetables specifically bifurcates as the admin requested. Categories are collapsed by default; each header shows product count, total rejected qty, supplied qty, rejection %, and value.
  - Expand All / Collapse All buttons + a search input that auto-opens matching sections. When a category has only ONE subtype, that subtype auto-expands to skip the extra click. Clicking a product row still drills into the L2 retailer-wise view (existing behavior preserved).
  - `products` state is passed to the memo so grouping is done client-side without new API calls. Modal max width bumped from `max-w-2xl` to `max-w-3xl` to fit the extra columns cleanly. All rows carry `data-testid` for automation.
  - Verified live on the preview: 6 categories collapsed by default; expanded Vegetables shows Hard(9), Semi Hard(33), Leafy(11), Other(1); Hard shows Taro Root, Beetroot, Corn, etc. with correct rejected/supplied/%/value.
- **Auto-Allocation: variant-specific + auto-indent skips disabled products + backdated invoice edit for Shradha (Feb 2026)**:
  - **Variant-specific auto-allocation** (Task 1): When a retailer's indent covers multiple variants of the same product (e.g. 10 pkts of 500g + 15 pkts of 1kg), Auto-Allocate now honors that variant split. New helpers `_split_alloc_across_variants` + `_match_variant_in_stock` in `/app/backend/routes/dispatch_planning.py`. `RetailerAllocation` gained `variant_indents: List[VariantIndentEntry]`. `GET /api/dispatch-plans` now returns the per-variant indent breakdown on `is_primary=true` retailer rows. `POST /api/dispatch-plans/auto-allocate` splits each retailer's allocated qty across the variants they asked for using largest-remainder rounding (integer qtys) with spillover to any variant with stock when the requested variant is out. Single-variant retailers and those with no variant_indents still fall back to the legacy single-variant assignment. Frontend `buildAllocPayload` passes `variant_indents` for every retailer. 7 unit tests at `/app/backend/tests/test_auto_allocation_variant_specific.py`. Live API test confirmed: retailer with 10x500g + 15x1kg indent now receives TWO enriched rows in the response.
  - **Auto-indent skips disabled products** (Task 2): Auto-indent generation for a retailer no longer surfaces products where the admin has toggled `show_on_portal=False` on the Retailer Catalogue. Added `_get_disabled_catalogue_product_ids(db)` helper in `/app/backend/forecasting/service.py`; disabled pids are stripped from `items` and recorded in `filtered_products` with `reason=disabled_on_portal`. If ALL forecast products are disabled, the endpoint returns a friendly message telling the admin to enable at least one product from Products -> Retailer Catalogue. Legacy v1 engine filters the same way at `/app/backend/forecasting/legacy_v1.py`. Testing agent verified with a toggle-and-restore flow on a live catalogue product.
  - **Backdated invoice edit permission extended to Shradha** (Task 3): Added `BACKDATED_INVOICE_STAFF_EMAILS = {"samrathsalunke2@gmail.com"}` and `_can_edit_backdated_invoice(current_user)` helper in `/app/backend/routes/retailer_portal.py`. Applied on `PUT /api/retailer-invoices/{id}`, `DELETE /api/retailer-invoices/{id}`, and `POST /api/retailer-invoices/{id}/regenerate`. Frontend mirror: `hasBackdatedInvoiceAccess()` helper + `BACKDATED_INVOICE_STAFF_EMAILS` constant in `/app/frontend/src/pages/admin/RetailerOrders.js`. `canEditDeleteInvoice()` and the Regenerate button visibility now use this helper. Verified: samrath sees Regenerate+Delete on backdated invoices, vanita does not, admin unchanged.
- **Auto-Allocation refined: 50% base + waterfall by lowest rejection (Feb 2026)**:
  - Old algorithm gave 1 unit to every non-Gold retailer, then Gold retailers got their full indent, then non-Gold filled by rejection %. This over-favoured Gold when the pool was tight and under-served retailers with a large indent + good history.
  - New algorithm (uniform for everyone - no Gold priority):
    1. Sort retailers by LOWEST rejection %.
    2. Step 1: give each retailer `ceil(indent_qty / 2)` from the pool in that order until the pool runs out.
    3. Step 2: waterfall - top up each retailer all the way to their FULL indent, one at a time, again in lowest-rejection order.
    4. Step 3 (surplus, unchanged): round-robin 1 unit at a time in lowest-rejection order.
  - Rounding for the 50% step is `ceil`, and capped at each retailer's indent so `indent=1 -> ceil(0.5)=1` doesn't overshoot.
  - Regression: `/app/backend/tests/test_auto_allocation_50pct.py` (6 unit tests covering shortage, Gold-no-priority, ceil rounding, hard shortage where the pool can't even cover step 1 for all, surplus, and zero-indent exclusion). All pass.
- **Labour salary revision: retroactive backdating heals payroll (Feb 2026)**:
  - Bug reported: user updated Kanta's OT rate from 37 to 50 via the pencil edit but her August payroll still showed OT at the old rate. Root cause: the pencil edit only accepts non-salary fields (correctly), while the Salary Revision (clock icon) defaults `effective_from` to today so rates apply forward. Any prior period keeps the older salary_history entry. Even when a past `effective_from` was used, the old backdating code just inserted a new entry with `effective_to` copied from the entry it "split", leaving overlapping/broken periods.
  - Backend fix: rewrote the backdated branch of `POST /api/labours/{id}/salary-revision` with a clean semantic:
    - Any entry entirely on-or-after `effective_from` has its rates replaced.
    - Any entry spanning `effective_from` is split (old rates before, new rates after with the original `effective_to`).
    - Adjacent entries with identical rates are merged.
    - Labourer's `default_*` rates always mirror the latest open-ended entry.
  - Frontend: Salary Revision modal now prefills the current rates so admin can correct one field (e.g. only OT) without re-typing the others. A prominent amber banner appears whenever `effective_from` is a past date, telling the admin that payroll from that date onwards will be recalculated.
  - Verified end-to-end: applying `ot=50, effective_from=2026-08-01` on Kanta collapsed her 2-entry history into a single clean `from=2026-08-01 to=None ot=50` row; her August payroll now shows `total_overtime_payment=150.0` (was ~110) and `final_payable=9060.0`.
  - Regression: `/app/backend/tests/test_labour_salary_revision_backdate.py` (2 tests - merge case + span-split case).
- **Dispatch Planning MRP: recency + sticker-preferred variant (Feb 2026)**:
  - Two chained bugs surfaced when user tested 26 Sep: (a) MRP was scoped to exact plan_date only so a Sticker saved on 20 Sep didn't apply to 25/26 Sep planning; (b) even when Sticker had a variant with a valid MRP, the loader still surfaced yesterday's dispatch variant (e.g. "600 gm") which didn't match any Sticker entry ("Pieces of 500+ gm").
  - Fix (a): `_get_mrp_for` and `/api/dispatch-plans/last-mrp` now return the MOST RECENT `daily_mrp` entry `date <= plan_date`. A Sticker MRP saved a few days ago stays effective until the admin updates it. Rows dated AFTER plan_date are still ignored.
  - Fix (b): default variant per product is chosen from Sticker entries first. Match order: 1) exact case-insensitive match with yesterday's most-used, 2) weight-normalized match (`_weight_gm` regex handles "600 gm" vs "600+ gm", "1kg", "500g" etc.), 3) first Sticker entry as fallback. Products with no yesterday dispatch but with a Sticker are covered by a final sweep so Rule 1 auto-fill still works.
  - Loader now prefers the fresh sticker-based `default_variant`/`default_mrp` over stale values persisted on a saved plan doc.
  - Verified on prod-synced data: Bottle Gourd (previously default_variant "400+ gm" / MRP 0) now correctly surfaces "Pieces of 500+ gm" @ 25 from 20 Sep Stickers; same for Cauliflower.
  - Regression test at `/app/backend/tests/test_dispatch_plan_mrp_from_stickers.py` seeds old/mid/future daily_mrp rows and asserts recency semantics + zero-fallback when history is deleted. Passes.
- **Dispatch Planning MRP: correct Stickers source is `daily_mrp` for plan date (Feb 2026)**:
  - Bug: previous fix pointed MRP lookup at `sticker_mrp_overrides` but the Stickers & MRP subtab actually writes to `daily_mrp` (keyed by `date`). Result: MRP came up blank even when the tab had valid entries (user reported Bottle Gourd on 26 Sep).
  - Fix: `_get_mrp_for(product_id, variant_id, variant_name, plan_date)` now queries `daily_mrp` with `date = plan_date`. Match order: (product_id, variant_id) -> (product_id, variant_name). Returns 0 (blank) if nothing exists for that exact date - no fallback to older daily_mrp rows, past dispatches, or sticker_mrp_overrides.
  - `_fill_defaults_from` preloads `daily_mrp` for the plan date so Rule 1 auto-fill on planned_qty entry uses the correct source.
  - `/api/dispatch-plans/last-mrp` now takes a `date` query param and reads `daily_mrp` scoped to that date.
  - Regression: `/app/backend/tests/test_dispatch_plan_mrp_from_stickers.py` seeds daily_mrp for the plan date (42), an older daily_mrp (99), a dispatch (77), and a sticker override (55). Asserts the endpoint returns 42 with `source=daily_mrp` on the plan date, 99 on the older date, 0 when the plan-date row is deleted (confirms no fallback), and 0 when the `date` param is missing. Passes.
- **Dispatch Planning: "Not Available" per-product flag (Feb 2026)**:
  - Added a "Not Available" column and checkbox at the product-level row on Dispatch Planning. Ticking dims the row and shows a red pill next to the product name.
  - Persisted on `dispatch_plans` (per plan_date + product_id). Save Changes includes it; loader returns it so the UI state is stable after reload.
  - `GET /api/dispatch-plans/for-retailer` now returns `not_available_product_ids` alongside `lines`, and excludes those products from `lines`. The dispatch modal in RetailerOrders filters `itemsToDispatch` by this set (info toast lists how many were hidden; error toast + modal cancel when every indent item is marked not-available).
  - Regression: `/app/backend/tests/test_dispatch_plan_not_available.py` seeds two products (hidden + visible) and asserts the API contract. Passes.
  - Testing agent iter 69: 100% pass on all six scenarios (UI, save, reload, dispatch filter, untick, API contract).
- **Dispatch Planning MRP: strict split of sticker vs formula (Feb 2026)**:
  - First variant row (Rule 1) is filled from the Stickers & MRP subtab (`sticker_mrp_overrides`) - blank if no override.
  - Every additional variant row (Rule 2) is filled by the proportional formula only: `ceil(newWeightGm * refMrp / refWeightGm)` using the first earlier row with (variant, mrp). If the weight cannot be parsed from either variant name, the MRP field stays blank so staff types it manually.
  - No API fallback for Rule 2 anymore - the sticker override is reserved strictly for Row 1. Backend `/api/dispatch-plans/last-mrp` still exists (unchanged) but Dispatch Planning no longer calls it.
- **Dispatch Planning MRP now sourced from Stickers & MRP subtab (Feb 2026)**:
  - Previously the auto-fill MRP cascaded through `daily_mrp` -> yesterday's `retailer_dispatches` -> sticker overrides, which surfaced stale MRPs.
  - New rule: MRP is fetched ONLY from `sticker_mrp_overrides` (populated by the Stickers & MRP subtab that sits directly before Dispatch Planning). No fallback to invoices/daily_mrp. If no sticker override exists for the (product, variant) pair, MRP is left blank so staff enters it manually.
  - Changes:
    - `_get_mrp_for(product_id, variant_id, variant_name)` now hits `sticker_mrp_overrides` only.
    - `_fill_defaults_from` (used for Rule 1 auto-fill on planned_qty entry) pre-loads all sticker overrides once and matches the yesterday-most-used variant against them. Blank when no match.
    - `/api/dispatch-plans/last-mrp` (used by Rule 2 API fallback on new variant commit) reads sticker overrides only.
  - Regression: `/app/backend/tests/test_dispatch_plan_mrp_from_stickers.py` seeds daily_mrp=99 and dispatch=77 for a test variant plus a sticker=42, verifies the endpoint returns 42 with source `sticker_override`; after deleting the sticker override, verifies the endpoint returns 0 (blank), confirming daily_mrp and dispatch history are truly ignored.
- **Dispatch Planning UX polish (Feb 2026)**:
  - Blank defaults: `BlankableNumberInput` and the outer-row "Planned Qty" span now show empty when value is 0 so staff no longer have to select-and-delete the placeholder zero on every field (big win on phones).
  - Toolbar centered: Save / Auto-Allocate All / Refresh buttons are now `justify-center flex-wrap` so they stack neatly on phone width with no horizontal scroll.
  - Collapse on allocate: per-product Auto-Allocate collapses that row after success; bulk Auto-Allocate All collapses every product it allocated. Keeps the list scannable after big bulk actions.
  - Toasts recentered: all Dispatch Planning toasts (validation errors, per-product allocated, bulk allocated, drift auto-realloc) now use `{ position: 'top-center' }`. Other portals (retailer / field team) keep the app-wide `top-right` default.
  - Testing agent iter 68: 100% on all four surfaces.
- **Dispatch Planning MRP autofill hotfix (Feb 2026)**:
  - Bug fix 1: Ratio-based MRP auto-fill now only fires on commit (dropdown-click / Enter / blur) instead of every keystroke. Previously, typing "300+ gm" character-by-character produced `ceil(3 * 25 / 500) = 1` on the first keystroke and the "only fill if empty" guard then prevented later correct computations. VariantCombobox's onChange signature is now `(value, { committed })`. `updateProductVariant` gates ratio + API fallback on `opts.committed === true`. Testing agent iter 67 verified: MRP stays 0 for all 7 keystrokes of "300+ gm", then becomes 15 (correct ratio) on Tab-blur.
  - Bug fix 2: Variant editor wrapped in `max-w-xl` (576px) so it stays compact on desktop instead of stretching the full expanded row. Mobile viewport unaffected.
- **Dispatch Planning MRP auto-fill v3 (Feb 2026)**:
  - Rule 1: When user types planned_qty>0 on the FIRST empty variant row, the row auto-fills variant name from yesterday's most-used variant and MRP from yesterday's most-common MRP for that product. Backend `_fill_defaults_from` now runs a D-1 pass then a D-2 pass with `fill_only_missing=True` so products with no yesterday history still get a helpful default from the day before.
  - Rule 2: When user picks a variant name on a NEW row (index>0), MRP is computed proportionally from the first earlier row that has both variant + mrp: `mrp = ceil(newWeightGm * refMrp / refWeightGm)`. Rounds UP (e.g. 23.2 -> 24). Falls back to the existing `/api/dispatch-plans/last-mrp` when weight cannot be parsed from the variant name. Never overwrites what the user has already typed.
  - Rule 3: Variant editor compacted for phone use - Qty/MRP columns w-20, inputs w-16 h-7 text-xs, padding tightened to p-1, X icon 12. Fits inside iPhone-portrait width without horizontal scroll.
  - Helpers `extractWeightGm(name)` and `computeRatioMrp(newName, refName, refMrp)` at top of `DispatchPlanning.jsx`.
  - Testing agent iter 66: 100% pass on both surfaces; regression test at `/app/backend/tests/test_dispatch_plan_defaults.py`.
- **Procurement DELETE now real-time recomputes + forward-chains (Feb 2026)**:
  - Root cause found after production data sync: prior fix only decremented purchase_qty using stale values; the recalc-from-procurement endpoint had a `.items` vs `.products` bug (never found any items), and neither flow forward-chained the next day's opening_qty. So on the 22-Sep Cauliflower case: after deleting the duplicate, `purchase_qty` never refreshed from live procurements, and 23-Sep opening stayed at the pre-delete closing.
  - Fix: New shared helper `recompute_purchase_wastage_and_chain(db, date, product_ids)` in `dashboard_analytics.py`:
    1. Recomputes `purchase_qty/value` on target date from LIVE procurements (kg-converted, deleted rows naturally excluded).
    2. Recomputes `avg_price` and `wastage_qty = max(0, opening + purchase - dispatch - closing)` for closed rows.
    3. Forward-chains: for every subsequent date with a stock row for the product, sets `opening_qty = prev day closing_qty` and recomputes wastage. Does NOT touch `closing_qty` (user physical-count field).
  - `DELETE /api/procurement/{id}` deletes the doc first, then calls the helper with the affected product ids so the recompute reads live remaining procurements only.
  - `POST /api/stock-status/recalculate-wastage-from-procurement` now also calls the helper (fixes the .items bug + adds forward-chain in one shot).
  - UI: "Recalculate Wastage for Date" button on Wastage Dashboard uses the same endpoint.
  - Regression: `/app/backend/tests/test_procurement_delete_wastage.py` covers create → close → delete → wastage recompute AND forward-chain opening on next-day row.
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

## Changelog — Feb 2026
### Regenerate concurrency hardening + Attendance Present+0 validation + Duplicate Invoice Report
**Regenerate race hardening** (`backend/routes/retailer_portal.py`):
- Optimistic-concurrency CAS on `revision_number`: claim filter + final `update_one` both check the row's current revision. A concurrent request that got past the lock still fails the CAS → `409`.
- New `expected_revision_number` body field. Frontend sends it; claim filter and final CAS both use it when present.
- **Cooldown (2s)**: if the row's `last_revised_on` is within the last 2s, claim is released and 409 returned. Protects legacy callers that don't send `expected_revision_number`.
- **Overpayment CN is cumulative per invoice_id** (not per revision). Formula: `remainder = paid − final_payable − Σ(prior overpayment CNs)`. Re-regenerating never over-credits.
- CN insert moved to AFTER the final CAS succeeds, so a losing request can never orphan a CN.
- Frontend uses a STABLE `Idempotency-Key = regen-<id>-rev<N>` so bursts coalesce via cache replay, and sends `expected_revision_number`.

Verification (preview, 5-way parallel + cooldown + cumulative):
- Scenario A (same idempotency key × 5): 5/5 — data always correct (rev=1, CN=1, ₹300). Extra 200s are byte-identical replays.
- Scenario B (different idempotency keys × 5, strict): 5/5 — exactly 1×200 + 4×409.
- Scenario C (no `expected_revision_number`, cooldown protects): 5/5 — rev=1, CN=1.
- Scenario D (stale expected_rev after a prior rev bump): 409 as designed.
- Scenario E (3 sequential regenerates on an overpaid invoice): cumulative CN stays at ₹300 (was 3×₹300 before fix).

**Attendance Present+0 validation** (`routes/attendance.py`, `routes/labour.py`, `pages/admin/FixedExpenses.js`, `pages/admin/LaborCosts.js`):
- `AttendanceRecord.working_hours` now `Optional[float] = None`.
- Rule: `status='present' AND working_hours==0` → `400 "Present employees must have working hours > 0..."`. Blank/null → coerced to 9.
- Mirrored in `/api/labour-attendance` + `/api/labour-attendance/bulk` for labourers.
- Frontend validates inline and sends `null` for blank so backend applies the default.

**Duplicate Invoice Report — admin page** (new):
- Backend: `GET /api/admin/duplicate-invoices-report` (read-only; verified no writes). Returns `total_duplicate_numbers`, `total_extra_rows`, `generated_at`, `groups[]` with per-copy linked dispatches / payments / credit notes.
- Frontend: new page at `/admin/duplicate-invoice-report` (`pages/admin/DuplicateInvoiceReport.js`). Sidebar entry added. Three summary tiles, expandable table per duplicate group. Preview DB currently shows **24 duplicate invoice numbers** / **30 extra rows**.

## Changelog — Feb 2026
### Revise/Regenerate duplicate-invoice fix + atomic invoice counter
`backend/routes/retailer_portal.py`:
- `POST /api/retailer-invoices/{invoice_id}/regenerate` now **updates the invoice in place** — same `id`, same `invoice_number`, same linked payments/dispatches. No delete + insert. Each run bumps `revision_number` via `$inc` and appends to `revision_history` via `$push` inside a single atomic update.
- **Atomic claim**: `find_one_and_update({id, revision_in_progress: {$ne: True}}, ...)` locks the invoice. Concurrent requests get `409 CONFLICT`. On error paths the lock is released in `finally`.
- **Idempotency-Key header**: results are cached per key in `regenerate_idempotency`; retries with the same key return the exact same response payload. Verified by curl.
- **Overpayment CN idempotent per (invoice_id, revision_number)**: even without the header, only one overpayment CN can exist for a given revision. Dedupe query keys off `source=="overpayment_on_regeneration"`.
- New helper `get_next_invoice_number()` uses `$max` seeding + atomic `$inc` on the `counters` collection — same pattern as `get_next_credit_note_number`. Replaces the max-seq scan + while-loop in the create-invoice flow.

`frontend/src/pages/admin/RetailerOrders.js`:
- `editSubmitting` + `regenerateSubmitting` guards short-circuit double clicks on Save & Regenerate and the standalone Regenerate button.
- Buttons disabled + label switches to "Saving..." while in-flight. New `data-testid`s: `edit-invoice-save-regenerate-btn`, `regenerate-invoice-btn-<id>`.
- Both call sites send an `Idempotency-Key` header (`regen-<invoiceId>-<ts>-<rand>`) so a retried request is coalesced server-side.

`backend/scripts/dry_run_duplicate_invoices.py` (NEW):
- READ-ONLY. Lists every `invoice_number` with more than one row, including linked dispatches, payments and credit notes.
- Explicit cleanup proposal for `JAY-INV-24OCT2026-001`: KEEP id, DELETE extras, RE-LINK ₹209.1 payment + dispatch, KEEP earliest overpayment CN, VOID + REVERSE the 3 extras on `JAY-INV-01NOV2026-001`.
- Latest report saved at `/app/dry_run_duplicate_invoices_report.txt` (preview DB: 24 duplicate invoice numbers found).

Preview verification (sandbox invoice, `paid=800`, `net_payable=500`):
- 5 parallel regenerate POSTs → 1 × HTTP 200 + 4 × HTTP 409. Invoice `revision_number = 1`. Exactly 1 overpayment CN of ₹300 created. No duplicate invoice rows. ✓
- Idempotency replay (same key, two sequential POSTs) → second returns cached response, `revision_number` stays at 1, CN count stays at 1. ✓

Still pending (explicit user ask — NOT shipped this round):
- Execute-cleanup endpoint for the duplicates (dry-run only approved).
- Unique index on `retailer_invoices.invoice_number` (will add as a one-shot admin button AFTER cleanup).

## Open backlog
- P0: Refactor `RetailerOrders.js` (>22.9k lines) + `retailer/Dashboard.js` (>9k lines) into sub-components (targeted search_replace only).
- P1: One-shot data-heal script for ~76 `retailer_indents` rows (Sep 25 -> today) where `variant_id` != canonical `qc_packaging` id for the given `variant_name`. UI overlay fix landed in Feb 2026; raw data still needs correcting for downstream reports (Stickers tab, procurement).
- P1: E2E testing for Hindi/Marathi translations across Retailer + Field portals.
- P1: Add "Credit Adjusted" metric card on the Payment Summary so Payments + Pending + Credit Adjusted reconciles visually with Net Receivable.
- P2: Payroll export with incentives breakdown to Excel/CSV.
- P2: Mobile/data-frugal optimizations for Retailer/Staff/Field portals.
- P2: WhatsApp notifications configuration panel.
- P3: Route optimization within a zone by area.

## Changelog — Feb 2026
### Fixed Expenses Payroll — missing-day deduction + single-month validation
`backend/routes/attendance.py` → `calculate_payroll`:
- Added validation: `date_from` and `date_to` must be in the same calendar month, else returns `400 "Payroll range must be within one calendar month"`.
- Payroll now considers only days in `[max(doj, date_from), min(lwd or ∞, date_to)]`; records outside employment window are ignored.
- Any day with **no attendance record** inside the window (additionally capped at `yesterday`, so today & future are never missing) is treated as **absent** and deducted at `daily_rate`.
- "Absent + Paid Leave ticked" is now explicitly **not deducted** (previously an overlapping aggregation could silently double-count).
- New per-employee fields in payload: `days_missing`, `unpaid_absent_days`, `absence_deduction`, `doj`, `lwd`.
- New summary field: `total_days_missing`.
- Saved attendance records are never modified by this flow.

`frontend/src/pages/admin/FixedExpenses.js`:
- Payroll table: new `MISSING` + `PAID LEAVE` columns (plus TOTAL footer).
- Payroll Detail modal: new "Days Missing (no record)", "Deducted Days (unpaid abs + missing)" tiles and an "Absence Deduction (n days × daily rate)" breakdown line.
- Error toast surfaces backend `detail` text (so "Payroll range must be within one calendar month" is shown verbatim).
- Hint "From & To must be within one calendar month" next to the Calculate button.
- Paid Leave checkbox already persists through `/api/attendance/save` (verified end-to-end).

Verified behaviours (preview DB):
- Different-month range → error toast ✓
- November 2026 (today = 2026-11-03) → `days_missing = 2` (Nov 1 & Nov 2) for all employees, Nov 3-30 excluded ✓
- July 2026 (before Gaurav's DOJ) → `days_missing = 0` for Gaurav & Dev; other employees → 31 ✓
- Transient September 2026 test (20 present + 1 absent+PL + 3 unpaid absent + 6 no-record) → `paid_leave=1`, `days_missing=6`, `unpaid_absent_days=9`, `absence_deduction=₹4500` (NOT ₹5000; the paid_leave day excluded) ✓
- Paid Leave checkbox saves and reloads as `true` ✓

Production acceptance (user to confirm):
- October 2026 → 0 missing days for everyone, 6 deducted days for Gaurav Kangiri.
- August 2026 → 1 missing day (31 Aug) for everyone.
- Any Absent day marked Paid Leave → not deducted.

## Tech stack (unchanged)
React 19 + FastAPI + MongoDB. Emergent LLM key for OpenAI GPT-4o. Emergent Cloud Object Storage.

## Changelog — Nov 2026 (tomorrow-indent cards + creator labels)
`backend/routes/users.py`:
- `/api/retailers-by-category/{category}`: creator label for each retailer's
  next upcoming indent now distinguishes four cases instead of showing blank:
  - `Generated by Retailer` (never includes the retailer name).
  - `Auto Generated by Admin` (forecasting pipeline / `is_auto_generated`).
  - `Auto Generated by <FT name>` (field-team auto indent — reads
    `generated_by` / `generated_by_name`).
  - `<admin or FT user name>` for explicit manual creates.
  Legacy docs with no creator fall back to "Admin" rather than "-".
- `/api/retailer-stats` now returns `tomorrow_indents_by_bucket`
  (live / new / dormant / onboarded_not_live / old_leads / churned / total)
  counting distinct retailers with a non-cancelled indent dated tomorrow IST.

`backend/routes/field_team.py` → `/api/field-team/portfolio-summary`:
- Each retailer_summary row now carries `has_tomorrow_indent: bool`.
- Top-level response carries the same `tomorrow_indents_by_bucket` map.

`frontend/src/pages/admin/RetailerOrders.js`:
- `RetailerStatCard` renders a compact "X/Y indents for tomorrow" chip under
  the big value on all seven lifecycle cards (Live / New / Onboarded Not
  Live / Dormant / Old Leads / Churned / Total).
- Category drill-down modal zone header now shows the same
  "X/Y indents for tomorrow" chip for every zone; expanding reveals a new
  "Tomorrow Indent" column (green ✓ Yes / "Not placed") and the existing
  "Created By" column for every bucket (previously only on New).

`frontend/src/pages/admin/UserManagement.js`:
- Retailer tab lifecycle cards gained the same tomorrow chip.

`frontend/src/pages/field_team/Dashboard.js`:
- Top retailer breakdown cards gained the "X/Y indents for tomorrow" chip.
- Bottom retailer list group headers gained the same chip.
- Hamburger "My Retailers" section shows "withTomorrow / total" per group
  and a green "Tmrw" badge on each retailer row that has a tomorrow indent.
- Category modal row design compacted (smaller font, tighter padding, no
  "Payable Now" caption line) so many more shops fit in one screen.

Verified in preview with throw-away indents:
- Jai Bhawani Traders Mundhwa: admin auto-gen → "Auto Generated by Admin".
- Tamanna Mart: FT auto-gen → "Auto Generated by Ayaz Md Rafik Shaikh".
- Retailer self-serve test indent → "Generated by Retailer" (name hidden).
Test indents cleaned up after screenshots.

## Files of interest
- `/app/frontend/src/pages/retailer/Dashboard.js` - Final Summary tab renders + earnings-summary call.
- `/app/frontend/src/components/DispatchPlanning.jsx` - dispatch planner UI.
- `/app/frontend/src/pages/admin/RetailerOrders.js` - massive admin file, holds Dispatch Planning tab and modal.
- `/app/backend/routes/retailer_portal.py` - retailer + earnings endpoints.
- `/app/backend/routes/dispatch_planning.py` - dispatch plan endpoints.

## Changelog — Dec 2026 (Field Team mobile view polish)
User reported several mobile-only pain points on the Field Team portal.
All fixes are mobile-first; desktop behaviour is unchanged.

`backend/routes/field_team.py` → `/api/field-team/portfolio-summary`
- Each `retailer_summaries` row now carries four new fields:
  - `payable_now_amount` — sum of pending across all pending invoices
    **except the most recent one** (the latest invoice is still "fresh"
    and should not be chased yet).
  - `payable_now_count`  — count of those invoices.
  - `total_overdue_amount` — sum of pending across **all** pending invoices.
  - `total_overdue_count`  — count of all pending invoices.
- Backward-compat: existing `immediately_payable` and `overdue` kept so
  the top portfolio-level cards don't break.

`frontend/src/pages/field_team/Dashboard.js`
- Header: Welcome and the five action buttons (Today's Closings,
  Today's Rejections, Record Rejection, My Tasks, Refresh) now stack on
  mobile. The buttons live in their own horizontal-scroll row below
  Welcome and show as icon-only on `< sm` so every control is reachable
  without a right-scroll.
- Retailer card (bottom list): the right-side `Payable Now` / `Overdue`
  numbers were redesigned as a compact two-column tile below the shop
  name. Each tile shows an uppercase caption, a right-aligned count pill
  (e.g. `27 inv`) and the amount. Overdue tile goes grey when 0.
- Retailer card now reads `payable_now_amount` / `payable_now_count` /
  `total_overdue_amount` / `total_overdue_count` from the new fields.
- Category modal (`Live / New / …` drill-down) now uses `w-[96vw]` on
  mobile with `sm:max-w-lg` on tablet+, so it stops looking off-centre on
  phones. Row amount also switched to the new `payable_now_amount`.
- Auto Indent modal, Pending-to-Go-Live modal, Zero-Indents-Yesterday
  modal and Pending-Payments modal all got the same
  `w-[96vw] max-w-[96vw] sm:max-w-…` treatment + tighter mobile padding.
- Outer dashboard container gets `overflow-x-hidden` so any stray wide
  child never again forces body horizontal scroll.

`frontend/src/App.css`
- Added `.main-content { max-width:100vw; overflow-x:hidden }` under the
  mobile breakpoint so any wide child in any dashboard stops pulling
  Radix dialogs off-centre on phones.
- Added `.no-scrollbar` helper used by the action-bar row.

Verified in preview (390×844 mobile viewport, Ayaz FT login):
- Header: Welcome row + 5 icon-only buttons all visible on-screen without
  horizontal scroll ✓
- Jai Bhawani Traders Mundhwa card → Payable Now ₹42,680 (27 inv) and
  Total Overdue ₹44,596 (28 inv) ✓  (API: same numbers.)
- Namo Balaji card → Payable Now ₹27,393 (12 inv), Total Overdue
  ₹29,860 (13 inv) ✓
- Live category modal opens centred, not shifted right ✓
- Auto Indent "Create Order for Retailer" modal opens centred, full-width
  content visible on phone ✓

## Changelog — Dec 2026 (date-wise P&L consistency)
One rejection formula at every level: product line, retailer header, day row.

`backend/routes/dashboard_analytics.py` → `get_pnl_report`
- Per-dispatch commission removed — it used to subtract the retailer's
  whole-day rejection from every one of their dispatches, double-counting
  commission when a retailer had >1 dispatch per day. Commission is now
  computed per line item inside the detailed-line loop and re-aggregated
  onto `day_data["retail_commission"]` and `summary.total_retail_commission`
  **after** `daily_pnl` is built.
- `daily_pnl[*].gross_profit`, `summary.gross_profit`, `retail_gross_profit`
  and the Excel "Day-wise P&L" sheet all use the single product-row
  formula:
    Profit = Net Revenue − Net COGS − Rejection COGS − Wastage − Commission − Transport
           = Gross MRP − Rejection MRP − COGS − Wastage − Commission − Transport
  Transport, which the All-view day row was silently dropping, is now
  included everywhere.
- `daily_pnl[*].gross_margin`, `.profit_per_unit`, `.net_profit` and the
  Excel summary row are recomputed from the finalised numbers so Σ days
  equals the summary.
- `summary.total_retail_rejection_cogs`, `total_retail_transport`,
  `unmatched_rejections_count`, `unmatched_rejections_value` and
  `unmatched_rejections_cogs` are new. Each day's payload gains
  `unmatched_rejections: [{product, variant, qty, rejection_value,
  rejection_cogs, reason}]` so Finance can see any rejection that
  couldn't be joined to a product line (product/variant mismatch).

`frontend/src/pages/admin/Dashboard.js`
- Retail-view and All-view retailer header rows now compute every column
  (Sales, Net Sales, Rejection MRP/COGS, COGS, Net COGS, Wastage,
  Commission, Transport, Profit) as the sum of that retailer's product
  rows — the old `rejectionByDateRetailer[date_retailer].cogs` lookup
  that could not be matched to line items is gone.
- All-view Day row now subtracts Rejection COGS as its own line and shows
  Net Sales in the Sales column (annotated "net of ₹X rejection").

`backend/tests/test_pnl_product_retailer_day_consistency.py` (new)
- Asserts, for every date in a range, that Σ product rows == retailer
  header == day row within ₹1 across every column, and lists any
  unmatched rejections. Smoke-runnable:
    cd /app/backend
    python3 tests/test_pnl_product_retailer_day_consistency.py 2026-11-21

### 21 Nov 2026 — before vs after
| Metric | BEFORE | AFTER | Δ |
|---|---|---|---|
| Retail commission (Σ line items) | ₹6,614.35 | ₹6,664.00 | +₹49.65 |
| Day row — Retail view Gross P/L  | ₹1,716.81 | ₹1,667.16 | −₹49.65 |
| Day row — All view Gross P/L     | ₹7,422.92 | ₹3,254.47 | −₹4,168.45 |
| Backend `daily_pnl[0].gross_profit` | ~₹16,591 | ₹3,254.47 | −₹13,336.59 |
| Backend `summary.gross_profit`      | ~₹16,591 | ₹3,254.87 | −₹13,336.19 |

The All-view day-row gap (₹4,168) is exactly `retail_rejection_cogs`
(₹4,118.80) plus the commission correction (₹49.65). The backend
summary/daily gap (₹13,336) additionally accounts for the dropped
transport (₹6,399.73) and the rejection MRP vs rejection COGS swap.

Consistency test over 2026-11-15 → 2026-11-25 (11 days, 238 retailer
headers) passes within ₹1 across every column.

No rejection recording, invoicing or credit-note logic was touched.

## Changelog — Dec 2026 (invoice print: restored "Credit Notes Adjusted" details table)
`frontend/src/pages/admin/RetailerOrders.js → buildInvoiceBodyHtml`
- Restores the Credit Notes Adjusted in this Invoice details table that
  commit cad604a (2026-11-15) dropped.  Reference block mirrored from
  `frontend/src/pages/retailer/Dashboard.js` ~line 2576 (which still
  rendered the same table on the retailer-side invoice print).
- Inserted immediately after the totals / FINAL PAYABLE section, before
  the `amount-words-section`.  Only renders when
  `invoice.credit_note_adjustments.length > 0 &&
   invoice.total_credit_adjusted > 0`.
- Reads **only** from the invoice document itself
  (`credit_note_adjustments`, `total_credit_adjusted`).  No cross-lookup
  into the `creditNotes` state — the old path left the block blank
  whenever an adjustment pre-dated the current CN cache.
- Groups by `original_invoice_number`, sorted ascending by
  `rejection_date`.  Each group header shows rejection date + original
  invoice number + group total; each row inside shows
  `credit_note_number`, credit note date, source label
  (`source === 'excess_payment'` → **Excess Payment**, else **Rejection**),
  the adjustment amount, and the rejection_details mini-table
  (product / qty / variant / reason / value).
- The `<table class="print-page-wrapper">` wrapper with the per-page
  `<thead>` / `<tfoot>` still carries the retailer + date + invoice
  number on every printed page.  The Hindi / Marathi language
  switch still flows through `getItemDisplayName` for product rows;
  the CN labels stay in English (matches the retailer-side block).
- Backend, DB and credit-note logic — unchanged.  No invoice is
  regenerated or modified.

Verified in preview (admin login, 29 Nov 2026):
- **Single print** of `LAX-INV-29NOV2026-001` (16 CN adjustments across 5
  original invoices) → print window write 47 KB, block present, footer
  "Total Credit Adjusted: −₹525.30" present, all 16 CN numbers rendered,
  grouped under the 5 original invoices (19/21/23/25/29 Nov).
- **Bulk print** of all 19 invoices for Pune East 1 (Hadapsar) on 29 Nov
  → single print window (262 KB), 19 `invoice-page` entries + 19 per-page
  headers, **exactly 7** CN blocks rendered — one for each invoice that
  has `total_credit_adjusted > 0` (OMX / NAM / MAY-002 / MAH-004 / ISH /
  MAY-001 / JAY).  Each matches the DB counts (adj_count 2–10) and
  amounts (₹96.90 – ₹374.00).  The other 12 invoices correctly skip
  the block.

## Changelog — Dec 2026 (Field Team top cards: align + unify logic with retailer cards)
`frontend/src/pages/field_team/Dashboard.js`
- The three top portfolio cards used to show `summary.immediately_payable`
  / `summary.overdue` / `summary.total_outstanding`, whose "whole-day
  rejection on every dispatch" derivation never matched Σ of the
  retailer-level cards the user actually tracks against.
- New `portfolioPayable` memo rolls every retailer into one bag:
  - Payable Now   = Σ `retailer.payable_now_amount`   / Σ `payable_now_count`
  - Total Overdue = Σ `retailer.total_overdue_amount` / Σ `total_overdue_count`
  - Outstanding   = Σ `retailer.outstanding`
  So the top cards are now literally Σ of the retailer cards shown below.
- Mobile layout re-authored: caption on top-left, icon chip on top-right,
  amount on its own line with `break-words`, and a pill badge
  (`119 inv` / `185 inv`) under the amount — same visual language as the
  retailer-level cards. No clipping of ₹1,00,000+ values inside a 390px
  3-column grid. Desktop (`sm:`) keeps the larger paddings and type.
- The "Avg Net Sales (15D)" / "Rejection % (15D)" row got the same
  caption-top, icon-top-right treatment so the "View" link no longer
  overlaps the value on narrow phones.

Verified on preview (390x844, Ayaz FT login):
- Payable Now card → ₹1,27,297 · **119 inv** (matches Σ retailer cards).
- Total Overdue card → ₹1,67,878 · **185 inv** (matches Σ retailer cards).
- Outstanding card  → ₹1,67,878 + "24 retailers · 2+ pending" link.
- All three fit in one row with no horizontal scroll, values fully
  visible, screenshot cross-checked.

## Changelog — Dec 2026 (Rejection Export CSV + Forecasting Doc)
**Backend** `backend/routes/admin.py`
- New route `GET /api/admin/download/forecasting-doc` returns
  `/app/backend/docs/forecasting.md` as an attachment named
  `vezlo-forecasting.md`. Admin-role only (403 for others, verified
  with field-team JWT).

**Backend** `backend/docs/forecasting.md` (new)
- Living document of the retailer demand-forecasting engine:
  one-line summary, the four maturity tiers (New/Growing/Established/
  Mature), the target variable + settlement window, the nightly
  pipeline, every feature the LightGBM model sees, the three
  post-processing guard-rails (rejection dampener, lifecycle bias,
  zone sanity cap), the auto-indent split-back, which Mongo
  collections are touched, the rollback env var, where each file
  lives in the repo and the Nov/Sep 2026 changelog entries.

**Frontend** `frontend/src/pages/admin/RetailerOrders.js`
- Rejection Loss card header now carries two admin-only buttons
  before the existing "View Details":
  1. **Export CSV** — client-side generates a BOM-prefixed UTF-8 CSV
     from the already-loaded `rejections` state, joined with the
     `retailers` state for zone + area. Columns: date, retailer, shop,
     zone, area, product, variant, qty, MRP, COGS, reason, remarks,
     recorded by, credit note no., CN status. Filename uses the card's
     current period, e.g. `rejections-2026-03-18-to-2026-12-14.csv`.
     Disabled while rejections are still loading.
  2. **Forecasting Doc** — downloads `vezlo-forecasting.md` via the
     admin endpoint above.
- Both buttons gated by the existing `isAdmin` flag
  (`getUser()?.role === 'admin'`).

Verified in preview:
- `GET /api/admin/download/forecasting-doc` → 200 OK, 14 KB markdown,
  correct `Content-Disposition` attachment header.
- Same endpoint with a staff JWT → 403.
- Admin UI click on Export CSV → downloaded 18 330-line CSV in a
  clean toast ("Exported 18329 rejections"). Sample row carries
  zone (`Pune East 2 (Keshavnagar)`) and area (`Manjari`) correctly
  joined from the retailers state.

## Changelog — Dec 2026 (Forecast vs Dispatch XLSX export)
**Backend** `backend/routes/admin.py`
- New admin-only endpoint `GET /api/admin/download/forecast-vs-dispatch-xlsx[?from_date=&to_date=]`
  streams an Excel workbook of every `vf_forecasts` row joined with the
  actual `retailer_dispatches` + `retailer_rejections`.
- Keys used for the join: exact `(retailer_id, product_id, variant_id, date)`
  with a product-level fallback `(retailer_id, product_id, date)` for
  forecasts that aggregate variants (`variant_id == ""`).
- Workbook uses `xlsxwriter` with `constant_memory=True` so 200 K rows
  don't balloon pod memory.  Numeric cells are NaN/Inf-guarded so brand-
  new (retailer × product) combos don't 500 the stream.
- Columns: Forecast Date, Retailer, Shop/Company, Zone, Area, Retailer
  Tier, Product, Variant, Forecast Qty, Lower, Upper, Model Used, Alert,
  Zone Median, Days Dispatched (7), Dispatch Frequency, Rejection Rate
  7d, Pending Exposure, Actual Dispatched Qty, Rejected Qty, Net
  Delivered Qty, Qty Delta, Last Dispatch Id, Generated At.
- 403 for every non-admin role (verified with field-team JWT).

**Frontend** `frontend/src/pages/admin/RetailerOrders.js`
- Added the third admin-only button in the Rejection Loss card header:
  **Forecast vs Dispatch** (icon: `FileSpreadsheet`). Downloads the
  workbook as `vezlo-forecast-vs-dispatch-YYYY-MM-DD.xlsx` with a
  loading toast (full export ~30 s / ~17 MB).

Verified in preview:
- 1-day slice `2026-11-29` → 3 330 rows, 362 with matching actual
  dispatches. Zones/areas joined correctly. Delta column populated
  (Chunilal Chodhri · Jayshree Market · Green Chilli: forecast 3 →
  actual 5 → delta +2).
- Full history (no date filter) → 219 054 rows, 17 MB xlsx, 37 s on
  pod.
- Staff JWT hitting the endpoint → 403.
