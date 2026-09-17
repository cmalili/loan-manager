import { useId, useState } from "react";
import { EmptyState } from "@/components/EmptyState";
import {
  buildPaymentCharts,
  centsToMoney,
  moneyToCents,
  proportion
} from "@/lib/dashboard";
import { formatDate, formatMoney } from "@/lib/format";
import type { DashboardSummary, Payment } from "@/lib/types";

const colors = [
  "var(--chart-blue)",
  "var(--chart-green)",
  "var(--chart-red)",
  "var(--chart-gold)",
  "var(--chart-muted)"
];

function ChartPanel({
  title,
  description,
  children,
  className = ""
}: {
  title: string;
  description: string;
  children: React.ReactNode;
  className?: string;
}) {
  const id = useId();
  return (
    <article className={`panel chart-panel ${className}`} aria-labelledby={id}>
      <div className="section-heading">
        <div>
          <h2 id={id}>{title}</h2>
          <p>{description}</p>
        </div>
      </div>
      {children}
    </article>
  );
}

function RingChart({
  rows,
  center,
  caption
}: {
  rows: { label: string; value: bigint; display: string; color: string }[];
  center: string;
  caption: string;
}) {
  const total = rows.reduce((sum, row) => sum + row.value, BigInt(0));
  let offset = 0;
  return (
    <div className="ring-layout">
      <div className="ring-wrap">
        <svg
          viewBox="0 0 160 160"
          role="img"
          aria-label={rows.map((row) => `${row.label}: ${row.display}`).join("; ")}
        >
          <circle
            cx="80"
            cy="80"
            r="64"
            fill="none"
            stroke="var(--surface-hover)"
            strokeWidth="16"
          />
          {rows.map((row) => {
            const length = proportion(row.value, total);
            const start = offset;
            offset += length;
            return (
              <circle
                key={row.label}
                cx="80"
                cy="80"
                r="64"
                fill="none"
                stroke={row.color}
                strokeWidth="16"
                pathLength="100"
                strokeDasharray={`${length} ${100 - length}`}
                strokeDashoffset={-start}
                transform="rotate(-90 80 80)"
              />
            );
          })}
        </svg>
        <div className="ring-label">
          <strong>{center}</strong>
          <span>{caption}</span>
        </div>
      </div>
      <dl className="chart-legend">
        {rows.map((row) => (
          <div key={row.label}>
            <dt>
              <i style={{ background: row.color }} />
              {row.label}
            </dt>
            <dd>{row.display}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

function HorizontalBars({
  rows,
  emptyMessage
}: {
  rows: { label: string; value: bigint }[];
  emptyMessage: string;
}) {
  const total = rows.reduce((sum, row) => sum + row.value, BigInt(0));
  const max = rows.reduce(
    (largest, row) => (row.value > largest ? row.value : largest),
    BigInt(0)
  );
  if (total === BigInt(0)) return <EmptyState message={emptyMessage} />;
  return (
    <ul className="chart-bars">
      {rows.map((row, index) => (
        <li key={row.label}>
          <div className="chart-bar-label">
            <span>{row.label}</span>
            <strong>{formatMoney(centsToMoney(row.value))}</strong>
          </div>
          <div className="chart-bar-track" aria-hidden="true">
            <span
              style={{
                width: `${proportion(row.value, max)}%`,
                background: colors[index % colors.length]
              }}
            />
          </div>
          <span className="chart-bar-share">
            {proportion(row.value, total).toFixed(1)}% of shown total
          </span>
        </li>
      ))}
    </ul>
  );
}

export function DashboardCharts({
  summary,
  payments,
  asOfDate
}: {
  summary: DashboardSummary;
  payments: Payment[];
  asOfDate: string;
}) {
  const [activityMode, setActivityMode] = useState<"amount" | "count">("amount");
  const charts = buildPaymentCharts(payments, asOfDate);
  const partial = charts.count < summary.recent_payment_count;
  const outstanding = moneyToCents(summary.total_outstanding_balance);
  const overdue = moneyToCents(summary.total_overdue_balance);
  const totalLoans =
    summary.active_loan_count + summary.overdue_loan_count + summary.closed_loan_count;
  const maxDay = charts.days.reduce((max, day) => {
    const value = activityMode === "amount" ? day.total : BigInt(day.count);
    return value > max ? value : max;
  }, BigInt(0));
  const periodDescription = partial
    ? `Last 7 days · ${charts.count} of ${summary.recent_payment_count} payments shown`
    : "Last 7 days";

  return (
    <>
      {partial ? (
        <p className="chart-coverage-note" role="note">
          Payment charts show {charts.count} of {summary.recent_payment_count} payments
          in the last 7 days, from the latest 100 records. Summary cards include the
          full period.
        </p>
      ) : null}
      <section className="dashboard-chart-grid" aria-label="Portfolio charts">
        <ChartPanel
          title="Repayment activity"
          description={periodDescription}
          className="activity-chart-panel"
        >
          <div className="chart-toolbar">
            <div className="chart-key-number">
              <strong>
                {activityMode === "amount"
                  ? formatMoney(centsToMoney(charts.total))
                  : charts.count}
              </strong>
              <span>
                {activityMode === "amount"
                  ? "Collected in shown payments"
                  : "Payments in shown records"}
              </span>
            </div>
            <div className="segmented-control" aria-label="Repayment chart measure">
              <button
                type="button"
                aria-pressed={activityMode === "amount"}
                onClick={() => setActivityMode("amount")}
              >
                Amount
              </button>
              <button
                type="button"
                aria-pressed={activityMode === "count"}
                onClick={() => setActivityMode("count")}
              >
                Count
              </button>
            </div>
          </div>
          {charts.count === 0 ? (
            <EmptyState message="No recorded payments in the last 7 days." />
          ) : (
            <div className="activity-plot">
              <div className="chart-axis" aria-hidden="true">
                <span>
                  {activityMode === "amount"
                    ? formatMoney(centsToMoney(maxDay))
                    : String(maxDay)}
                </span>
                <span>0</span>
              </div>
              <div className="activity-columns">
                {charts.days.map((day) => {
                  const value =
                    activityMode === "amount" ? day.total : BigInt(day.count);
                  const amount = formatMoney(centsToMoney(day.total));
                  return (
                    <div className="activity-column" key={day.date}>
                      <button
                        type="button"
                        className="activity-bar-button"
                        aria-label={`${formatDate(day.date)}: ${amount}, ${day.count} payments`}
                      >
                        <span
                          className="activity-bar"
                          style={{ height: `${proportion(value, maxDay)}%` }}
                        />
                        <span className="chart-tooltip">
                          {formatDate(day.date)}
                          <strong>{amount}</strong>
                          {day.count} payments
                        </span>
                      </button>
                      <span className="activity-day">{day.label}</span>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
          <details className="chart-data">
            <summary>View daily values</summary>
            <div className="table-wrap">
              <table>
                <caption className="sr-only">
                  Repayment activity in shown records
                </caption>
                <thead>
                  <tr>
                    <th>Date</th>
                    <th>Payments</th>
                    <th>Amount</th>
                  </tr>
                </thead>
                <tbody>
                  {charts.days.map((day) => (
                    <tr key={day.date}>
                      <td>{formatDate(day.date)}</td>
                      <td>{day.count}</td>
                      <td>{formatMoney(centsToMoney(day.total))}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
        </ChartPanel>

        <ChartPanel
          title="Loan status"
          description="Active, overdue, and closed loans"
          className="status-chart-panel"
        >
          {totalLoans === 0 ? (
            <EmptyState message="No issued loans to show yet." />
          ) : (
            <RingChart
              center={String(totalLoans)}
              caption="loans"
              rows={[
                {
                  label: "Active",
                  value: BigInt(summary.active_loan_count),
                  display: String(summary.active_loan_count),
                  color: colors[0]
                },
                {
                  label: "Overdue",
                  value: BigInt(summary.overdue_loan_count),
                  display: String(summary.overdue_loan_count),
                  color: colors[2]
                },
                {
                  label: "Closed",
                  value: BigInt(summary.closed_loan_count),
                  display: String(summary.closed_loan_count),
                  color: colors[1]
                }
              ]}
            />
          )}
        </ChartPanel>

        <ChartPanel
          title="Overdue exposure"
          description="Share of total outstanding balance"
        >
          {outstanding === BigInt(0) ? (
            <EmptyState message="No outstanding balance to show." />
          ) : (
            <RingChart
              center={`${proportion(overdue, outstanding).toFixed(1)}%`}
              caption="overdue"
              rows={[
                {
                  label: "Overdue",
                  value: overdue,
                  display: formatMoney(centsToMoney(overdue)),
                  color: colors[2]
                },
                {
                  label: "Other outstanding",
                  value: outstanding - overdue,
                  display: formatMoney(centsToMoney(outstanding - overdue)),
                  color: colors[0]
                }
              ]}
            />
          )}
        </ChartPanel>

        <ChartPanel title="Payment methods" description={periodDescription}>
          <HorizontalBars
            rows={charts.methods}
            emptyMessage="No payment methods to show for this period."
          />
        </ChartPanel>

        <ChartPanel title="Payment allocation" description={periodDescription}>
          <HorizontalBars
            rows={charts.allocations}
            emptyMessage="No payment allocations to show for this period."
          />
        </ChartPanel>
      </section>
    </>
  );
}
