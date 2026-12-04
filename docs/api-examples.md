# API Examples

These examples assume the backend is running at `http://localhost:8000` and an
admin user exists.

## Login

```bash
TOKEN="$(
  curl -s http://localhost:8000/api/v1/auth/login \
    -H 'Content-Type: application/json' \
    -d '{"email":"admin@example.com","password":"secret-pass"}' \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])'
)"
```

## Create A Borrower

```bash
curl http://localhost:8000/api/v1/borrowers/ \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
    "full_name": "Example Borrower",
    "phone_number": "555-0100",
    "external_id_number": "EX-001",
    "address": "123 Main St",
    "notes": "API example",
    "status": "active"
  }'
```

## Create A Loan

Use the authenticated admin user's `id` as `created_by_user_id`. Version 1
supports only one active loan per borrower.

```bash
curl http://localhost:8000/api/v1/loans/ \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
    "borrower_id": "BORROWER_UUID",
    "created_by_user_id": "ADMIN_USER_UUID",
    "principal_amount": "1000.00",
    "repayment_frequency": "weekly",
    "term_length": 4,
    "start_date": "2026-05-13",
    "status": "active",
    "grace_period_days": 7,
    "notes": "API example"
  }'
```

## View Repayment Schedule

```bash
curl http://localhost:8000/api/v1/loans/LOAN_UUID/schedule \
  -H "Authorization: Bearer $TOKEN"
```

## Record A Payment

Payment allocation is computed by backend financial rules in this order:
late-charge interest, late-charge principal, regular interest, regular
principal.

```bash
curl http://localhost:8000/api/v1/payments/ \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
    "loan_id": "LOAN_UUID",
    "borrower_id": "BORROWER_UUID",
    "recorded_by_user_id": "ADMIN_USER_UUID",
    "amount": "100.00",
    "payment_date": "2026-05-13",
    "payment_method": "Cash",
    "reference_code": "RCPT-001",
    "notes": "API example payment"
  }'
```

## Reporting

```bash
curl 'http://localhost:8000/api/v1/reports/dashboard-summary?as_of_date=2026-05-13' \
  -H "Authorization: Bearer $TOKEN"

curl 'http://localhost:8000/api/v1/reports/overdue-loans?as_of_date=2026-05-13' \
  -H "Authorization: Bearer $TOKEN"

curl 'http://localhost:8000/api/v1/reports/recent-payments?limit=10' \
  -H "Authorization: Bearer $TOKEN"
```
## Payment reversal and correction

Authenticated history and admin correction endpoints, examples, errors and rollout
are documented in [Payment corrections](payment-corrections.md).
