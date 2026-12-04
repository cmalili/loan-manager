# ER Diagram

This document shows the Version 1 entity-relationship model for the loan management system.

![ER Diagram](./diagrams/loan_app_er_diagram_crowsfoot.png)

## Main entities
- User
- Borrower
- Loan
- RepaymentScheduleItem
- Payment
- PaymentAllocation
- LateCharge
- AuditLog
## Post-MVP addition: payment reversals

`payments` has an optional one-to-one `payment_reversals` record through unique
`payment_id`. A reversal optionally references a distinct replacement payment via
unique `replacement_payment_id`. Each reversal belongs to the administering user.
All three foreign keys restrict deletion. Original payment allocations remain
attached to their original payment. See [Payment corrections](payment-corrections.md).
