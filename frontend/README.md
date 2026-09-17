# Frontend

Next.js frontend for the internal Loan Manager system.

## Structure

- `src/app/` contains App Router pages.
- `src/components/` contains shared UI and auth shell components.
- `src/lib/` contains API client, types, and formatting helpers.
- `src/styles/` contains global application styling.
- `public/` contains static assets.
- `tests/` contains dashboard calculation tests.

## Local Setup

```bash
npm install
cp .env.local.example .env.local
```

Set `NEXT_PUBLIC_API_BASE_URL` to the backend API base URL. For local backend
defaults, use:

```bash
NEXT_PUBLIC_API_BASE_URL=http://localhost:8000/api/v1
```

Run the app:

```bash
npm run dev
```

Verify the app:

```bash
npm run lint
npm run format:check
npm run typecheck
npm run build
```

## Dashboard charts

The dashboard uses the existing reporting API for portfolio counts and balances.
Payment charts cover the last seven calendar days within the latest 100 recorded
payments. A coverage notice appears when the summary reports more payments than
are available in that sample. Methods beyond the four largest are grouped into
“Other methods” when needed, preserving the shown total. All monetary aggregation
uses integer cents; floating-point values are used only for visual proportions.

Run the chart calculation tests with Node.js 22.6 or later:

```bash
npm test
```

The UI shares panel spacing, corner radii, headings, form controls, and status
colors through `src/styles/globals.css`. Chart colors are defined alongside those
tokens. Daily chart values are also available in an expandable table.
