# Mr Organix - Test Credentials

## Admin Portal
- **Email**: admin@freshflow.com
- **Password**: admin123
- **URL**: https://harvest-hub-384.preview.emergentagent.com

## Retailer Portal Test Accounts
| Shop Name | Email | Password | Status |
|-----------|-------|----------|--------|
| Bagwan Fruit Shop, Baner | jameel@gmail.com | retailer123 | Active |
| Bhairavnath Provision Stores | sunil@gmail.com | retailer123 | Active |

## Churned Retailer (for testing login block)
| Shop Name | Email | Status |
|-----------|-------|--------|
| Balaji Agro Mart, Baner | mayaa.mane@gmail.com | Churned |

## Staff Account (Vanita Chopade)
- **Email**: vanitachopade99@gmail.com
- **Password**: staff123
- **Role**: Staff

## Staff Account (Samrath Salunke)
- **Email**: samrathsalunke2@gmail.com
- **Password**: staff123
- **Role**: Staff

## Field Team Accounts
| Name | Email | Password | Assigned Retailers |
|------|-------|----------|-------------------|
| Ayaz Md Rafik Shaikh | ayaz.shaikh2025@gmail.com | fieldteam123 | 16 retailers including Tamanna Mart, Anjali Supermarket |

## Retailer Portal
- **URL**: https://harvest-hub-384.preview.emergentagent.com/login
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
- **August 10, 2026**: Reset Field Team passwords to 'fieldteam123' for all 3 field team users
- **August 3, 2026**: Fixed Field Team backend queries to use `assigned_to` array instead of Staff model
- **August 1, 2026**: Field Team Dashboard implemented. Ayaz has 1 retailer assigned (Tamanna Mart)
- **July 13, 2026**: Retailer passwords set to 'retailer123' for Tamanna Mart and Bagwan
- Production credentials may differ - this file is for preview/testing only
- Database: `test_database`
