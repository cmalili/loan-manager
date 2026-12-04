# Payment reversals and corrections

Administrators can reverse a recorded payment in full, or reverse it and record
a linked replacement in one transaction. Staff can inspect the history but cannot
perform either action. This is a bookkeeping correction, not a cash refund.

## Effective-date policy

- Reversals take effect on the application server's current date. They cannot be
  backdated. The original payment date, recorded timestamp, amount and allocation
  rows remain unchanged.
- Later payments retain their original allocations. Reversing an older payment
  does not replay the loan as if that payment had never occurred.
- A replacement may have a historical payment date (admins only), but allocation
  uses the current balances at correction time. Its original-payment link leads
  to the reversal's effective date and timestamp.
- Existing obligations are processed through today before reversing allocations.
  The exact allocated amounts are subtracted from the corresponding paid fields;
  waivers are unchanged. Existing late-charge principal and accrued interest are
  preserved. Restored late-charge principal resumes accrual in subsequent periods;
  completed periods during which it was paid are not charged retrospectively.
- After the reversal and any replacement, normal overdue rules run again. Newly
  unpaid overdue installments may produce a one-time late charge under the existing
  7-day grace / 10% policy, including the standard periodic accrual measured from
  the installment's grace-end trigger date. Existing late charges are not recreated
  or increased. A correction therefore does not promise to change the total balance
  by only the difference between the two payment amounts.
- Replacement allocation happens before this final overdue pass so a temporary
  unpaid balance between reversal and replacement does not itself create a charge.
- All money uses Decimal/NUMERIC and the existing allocation order. Future payment
  dates and overpayments are rejected.

This policy preserves posted history. Historical replay/reassessment of previously
posted charges is a separate workflow. Existing dashboard reports represent current
financial state and net recorded payments, not immutable historical snapshots or a
cash-refund ledger.

## Integrity and concurrency

The reversal, optional replacement, paid-field changes, status changes and audit
entries commit together. An invalid replacement rolls the entire operation back.
Original allocation rows remain evidence; current paid totals must exclude
allocations belonging to reversed payments.

Borrower row locks serialize payment entry, corrections, loan creation and overdue
processing. Cross-borrower corrections acquire locks in UUID order. Repeated or
concurrent reversal attempts return HTTP 409 after the first succeeds. A lost
network response should be resolved by refreshing the payment's detail/history;
never enter an unlinked replacement to guess whether a correction succeeded.

Closed loans reopen according to their remaining balance and delinquency state.
A reversal that would create a second `active` loan is rejected atomically. The
existing V1 index applies specifically to `active`, not every non-closed status.
Draft, cancelled, defaulted and restructured loans require review before correction.
Inconsistent allocations also fail closed rather than guessing a balance.

## Staff workflow

1. Open **Payments**. Payment history initially includes all borrowers; borrower
   and loan selection filter it. History is paginated and includes reversed rows.
2. Choose **View** to inspect the original amount, date, reference and allocations.
3. As an admin, choose **Reverse only** or **Reverse and record replacement**.
4. Supply a reason and, for corrections, verify the replacement borrower, loan,
   amount, date, method and reference. Check the confirmation box and submit.
5. Inspect the reversal actor, timestamp and reason. Follow **View replacement
   payment** / **View original payment** to navigate the correction chain.

The selected loan and schedule refresh after a successful mutation. Staff do not
see reversal controls; the API independently enforces admin authorization.

## API

- `GET /api/v1/payments/context` returns the server's current business date for
  entry defaults and future-date validation, avoiding browser timezone mismatches.
- `GET /api/v1/payments/?loan_id=...&borrower_id=...&limit=25&offset=0`
  returns all statuses, newest recorded timestamp first. Filters are optional;
  limit is 1–100. Authentication is required.
- `GET /api/v1/payments/{payment_id}` returns allocations, reversal evidence and
  `correction_of_payment_id` when applicable.
- `POST /api/v1/payments/{payment_id}/reverse` requires an active admin. The actor
  is taken from authentication; client-supplied actor/effective-date fields fail
  validation. The response is the original payment with its reversal record.

```json
{
  "reason": "Amount entered as 50 instead of 20",
  "replacement": {
    "loan_id": "<target-loan-uuid>",
    "borrower_id": "<target-borrower-uuid>",
    "amount": "20.00",
    "payment_date": "2026-09-21",
    "payment_method": "cash",
    "reference_code": "CORRECTION-001",
    "notes": "Corrected amount"
  }
}
```

Omit `replacement` for reversal only. Errors: 401 unauthenticated, 403 non-admin,
404 unknown payment/target, 409 already reversed or conflicting financial state,
400 invalid business data, 422 malformed input or blank reason.

## Schema and rollout

Migration `7d53c0b9a421` adds `payment_reversals` with a unique original payment,
optional unique replacement payment, required actor/reason/effective date, and
recorded timestamp. Payment and user references use `ON DELETE RESTRICT`.
Existing payments and allocations are preserved; no balance columns are added.

Run `alembic upgrade head` with the deployment's database configuration before
starting the new backend, then deploy the frontend. Take the normal database
backup first. The migration's downgrade deliberately refuses to remove a populated
reversal table: retain the additive table when rolling back application code.

The automated PostgreSQL suite uses the explicitly supplied disposable
`LOAN_MANAGER_INTEGRATION_DATABASE_URL`. It covers monetary restoration, later
payments, correction chains, cross-borrower corrections, rollback, closed loans,
active-loan conflicts, duplicate/concurrent submissions, backdating, late charges,
waivers, authorization and reporting visibility.

Local verification: 109 backend unit tests (including reversal-service,
route-mapping and request-schema cases that run without PostgreSQL) and 25
PostgreSQL integration tests passed, Alembic detected no model/schema drift, and
frontend lint, formatting, type checking, tests and production build passed.
Browser QA verified failed-overpayment recovery, successful atomic replacement,
original/replacement navigation, staff controls, and the mobile correction form.
`httpx` is a development-only dependency for the FastAPI integration test client.
