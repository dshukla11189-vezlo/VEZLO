# VEZLO - Test Credentials

## Admin Portal
- **Email**: admin@freshflow.com
- **Password**: admin123
- **URL**: https://produce-hub-122.preview.emergentagent.com

## Retailer Portal Test Accounts
| Shop Name | Email | Password | Status |
|-----------|-------|----------|--------|
| Bagwan Fruit Shop, Baner | jameel@gmail.com | retailer123 | Active |
| Bhairavnath Provision Stores | sunil@gmail.com | retailer123 | Active |

## Churned Retailer (for testing login block)
| Shop Name | Email | Status |
|-----------|-------|--------|
| Balaji Agro Mart, Baner | mayaa.mane@gmail.com | Churned |

## Old Leads (blocked from login — see /api/retailer-stats auto-flip)
Retailers with status `old_leads` are blocked from logging in with the message:
"Account Blocked. Contact Vezlo team at below details: email: vezlofreshtech@gmail.com number: 9987919966".
Admin can reactivate by changing status back to Active in User Management → Retailer edit modal.
The `auto_old_leads_marked` flag prevents re-flipping once admin has reactivated.

## Staff Account (Vanita Chopade)
- **Email**: vanitachopade99@gmail.com
- **Password**: staff123
- **Role**: Staff

## Staff Account (Shradha Salunke)
- **Email**: samrathsalunke2@gmail.com
- **Password**: staff123
- **Role**: Staff
- **Display name in DB**: Shradha Salunke (email retains legacy "samrath" prefix)

## Field Team Accounts
| Name | Email | Password | Role |
|------|-------|----------|------|
| Ayaz Md Rafik Shaikh | ayaz.shaikh2025@gmail.com | fieldteam123 | field_team |
| Gaurav Kangiri | gauravkangiri@gmail.com | fieldteam123 | field_team |
| Dev Vishal Patole | patoledev4@gmail.com | fieldteam123 | field_team |

> Note (Feb 2026): The Ayaz password was reset in the preview DB during the FT Closing Inventory wiring work. If a future agent sees "Invalid credentials" for any FT account, re-hash the password via `bcrypt.hashpw(b'fieldteam123', bcrypt.gensalt())` and update `users.password` directly.

## Retailer Portal
- **URL**: https://produce-hub-122.preview.emergentagent.com/login
- **Standard Password**: retailer123

### Primary Test Retailers:
| Shop Name | Email | Password |
|-----------|-------|----------|
| Tamanna Mart | tamannamart08@gmail.com | retailer123 |
| Bagwan Fruit Shop, Baner | jameel@gmail.com | retailer123 |

### Other Retailers in Preview DB (no password set):
| Shop Name | Email |
|-----------|-------|
| Jai Bhawani Traders Mundhwa | bhaveshdewasi803@gmail.com |
| Park Way Mart | rohansirvi69@gmail.com |
| Savtamali | kharatsarika013@gmail.com |
| Puneri Fresh Mart | puneri@gmail.com |
| Narang Super Mart | Narangsupermart@gmail.com |

## Notes
- **Nov 14, 2026**: Re-hashed admin@freshflow.com password to `admin123` after the Nov production data resync wiped the preview password field. Same procedure as the FT accounts if any other user shows "Invalid credentials" after a resync: `bcrypt.hashpw(b'<password>', bcrypt.gensalt())` and update `users.password` directly.
- **February 2026**: Named-staff allowlist added for Products tab (`PRODUCTS_STAFF_ALLOWLIST` in `backend/dependencies.py` + `frontend/src/utils/auth.js`). Currently only Shradha Salunke (`samrathsalunke2@gmail.com`) is on it. Re-hashed Shradha + Vanita passwords to `staff123` during the verify step.
- **September 2, 2026**: Fixed Field Team passwords to 'fieldteam123' for all 3 field team users
- **August 10, 2026**: Reset Field Team passwords to 'fieldteam123' for all 3 field team users
- **August 3, 2026**: Fixed Field Team backend queries to use `assigned_to` array instead of Staff model
- **August 1, 2026**: Field Team Dashboard implemented. Ayaz has 1 retailer assigned (Tamanna Mart)
- **July 13, 2026**: Retailer passwords set to 'retailer123' for Tamanna Mart and Bagwan
- Production credentials may differ - this file is for preview/testing only
- Database: `test_database`
