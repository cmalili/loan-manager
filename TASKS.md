# Current Tasks

This file tracks the current actionable tasks for the Loan Manager project.

## Current Focus
The MVP is deployed. The current post-MVP feature is audited payment reversal
and atomic correction, implemented across the backend and frontend. Its production
migration and application rollout are pending. See `docs/payment-corrections.md`.

## Immediate Tasks
- [x] Post-MVP: implement admin payment reversal and atomic linked correction end to end
- [x] Preserve original history and test concurrency, rollback, late charges and reopening
- [ ] Deploy payment-correction migration `7d53c0b9a421` and updated backend/frontend
- [x] Implement user authentication
- [x] Add password hashing and verification
- [x] Restrict endpoints by role
- [x] Limit correction/reversal actions to admin users
- [x] Test auth and permissions flows

## Near-Term Tasks
- [x] Frontend Phase 9A: set up application structure, routing, auth state, and API client
- [x] Generate visual concepts for the core internal tool screens
- [x] Frontend Phase 9B: complete borrower detail/edit/deactivation flows
- [x] Frontend Phase 9C: build loan detail and repayment schedule views
- [x] Frontend Phase 9D: browser-test payment entry and recent payment views
- [x] Frontend Phase 9E: browser-test overdue and dashboard reporting views
- [x] Frontend Phase 9F: integration polish, protected routes, and UI flow testing

## Project Hygiene
- [x] Commit current database milestone
- [x] Push current progress to GitHub
- [x] Add PostgreSQL and Alembic setup notes to README
- [x] Add required backend dependencies to a project dependency file
- [x] Add Docker Compose setup for local PostgreSQL
- [x] Add PostgreSQL API workflow integration test
- [x] Add API usage examples
- [x] Add deployment notes
- [x] Add backend and frontend Dockerfiles
- [x] Add first-admin bootstrap script
- [x] Add MVP release candidate runbook
- [x] Add backend unit coverage for the admin bootstrap script
- [x] Add backend and frontend linting/formatting checks
- [x] Run clean Compose-based MVP release rehearsal

## Notes
- The PostgreSQL database is running locally.
- The initial Alembic migration has been applied successfully.
- The database tables now exist.
- The borrower vertical slice is now working end to end.
- Phase 3 loan creation and validation is now implemented and wired into the app.
- Phase 4 repayment schedule generation is now implemented and tested.
- Phase 5 payment recording and allocation is now implemented and tested.
- Phase 6 overdue logic and late charges is now implemented and tested.
- Phase 7 audit logging and reporting is now implemented and tested.
- Phase 8 authentication and authorization is now implemented and tested.
- Phase 9A frontend foundation is implemented.
- The hybrid UI direction is selected and implemented: Branch Desk for core workflows, Ledger Console for reporting density, and Collections Board for overdue work.
- Borrower edit/deactivation, loan detail/schedule, payment allocation result, overdue queue, and dashboard reporting screens are wired into the frontend.
- Chrome was updated to 148.0.7778.167 and end-to-end browser QA passed for login, borrower create/edit, loan creation/schedule, payment allocation, dashboard, overdue, and mobile overflow checks.
- Phase 10 quality, deployment, and documentation work is complete.
- A clean Compose-based MVP release rehearsal has passed: images built, Alembic migrations applied, first admin bootstrap succeeded, backend health/readiness responded, frontend login responded, and admin login succeeded.
- PostgreSQL integration workflow testing has passed against a disposable database.
- The frontend has been upgraded to Next.js 15.5.18 with audited production dependencies.
