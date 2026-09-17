"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle,
  ArrowUpRight,
  Banknote,
  CheckCircle2,
  Receipt,
  RotateCw
} from "lucide-react";
import { useAuth } from "@/components/AuthProvider";
import { DashboardCharts } from "@/components/DashboardCharts";
import { EmptyState } from "@/components/EmptyState";
import { Notice } from "@/components/Notice";
import { PageHeader } from "@/components/PageHeader";
import { ProtectedPage } from "@/components/ProtectedPage";
import { StatusBadge } from "@/components/StatusBadge";
import { getDashboardSummary, listRecentPayments } from "@/lib/api";
import { formatDate, formatMoney, todayIsoDate } from "@/lib/format";
import type { DashboardSummary, Payment } from "@/lib/types";

export default function DashboardPage() {
  return (
    <ProtectedPage>
      <DashboardContent />
    </ProtectedPage>
  );
}

function DashboardContent() {
  const { token } = useAuth();
  const [data, setData] = useState<{
    summary: DashboardSummary;
    payments: Payment[];
    asOfDate: string;
  } | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    if (!token) return;
    setIsLoading(true);
    setError(null);
    try {
      const asOfDate = todayIsoDate();
      const [summary, payments] = await Promise.all([
        getDashboardSummary(token, asOfDate),
        listRecentPayments(token, 100)
      ]);
      setData({ summary, payments, asOfDate });
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Dashboard load failed");
    } finally {
      setIsLoading(false);
    }
  }, [token]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const metrics = data
    ? [
        {
          label: "Outstanding balance",
          value: formatMoney(data.summary.total_outstanding_balance),
          detail: "Across active and overdue loans",
          icon: Banknote
        },
        {
          label: "Overdue balance",
          value: formatMoney(data.summary.total_overdue_balance),
          detail: `${data.summary.overdue_loan_count} loans requiring attention`,
          icon: AlertTriangle
        },
        {
          label: "Payments received",
          value: formatMoney(data.summary.recent_payment_total),
          detail: `${data.summary.recent_payment_count} payments · last 7 days`,
          icon: Receipt
        },
        {
          label: "Closed loans",
          value: String(data.summary.closed_loan_count),
          detail: "Fully settled loans",
          icon: CheckCircle2
        }
      ]
    : [];

  return (
    <div className="page-stack">
      <PageHeader
        eyebrow="Workspace"
        title="Dashboard"
        description="Your portfolio, repayments, and collections at a glance."
        actions={
          <button
            className="secondary-button"
            disabled={isLoading}
            onClick={() => void refresh()}
            type="button"
          >
            <RotateCw size={16} aria-hidden="true" />
            {isLoading ? "Refreshing…" : "Refresh"}
          </button>
        }
      />
      {error ? (
        <Notice tone="error">
          {error}
          {data ? " Showing the last loaded data." : " Use Refresh to try again."}
        </Notice>
      ) : null}
      {!data && isLoading ? (
        <section className="panel dashboard-loading" role="status">
          <div className="spinner" />
          <p>Loading your portfolio…</p>
        </section>
      ) : null}
      {data ? (
        <>
          <section
            className="metric-grid"
            aria-label="Portfolio summary"
            aria-busy={isLoading}
          >
            {metrics.map((metric) => (
              <article className="metric-card" key={metric.label}>
                <div className="metric-icon">
                  <metric.icon size={18} aria-hidden="true" />
                </div>
                <div>
                  <p>{metric.label}</p>
                  <strong>{metric.value}</strong>
                  <span>{metric.detail}</span>
                </div>
              </article>
            ))}
          </section>
          <DashboardCharts
            summary={data.summary}
            payments={data.payments}
            asOfDate={data.asOfDate}
          />
          <section className="panel ledger-panel">
            <div className="section-heading">
              <div>
                <h2>Recent payments</h2>
                <p>
                  Latest 8 recorded payments · portfolio as of{" "}
                  {formatDate(data.asOfDate)}
                </p>
              </div>
              <Link className="text-link" href="/payments">
                Record a payment <ArrowUpRight size={15} aria-hidden="true" />
              </Link>
            </div>
            {data.payments.length === 0 ? (
              <EmptyState message="No payments have been recorded yet." />
            ) : (
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>Payment date</th>
                      <th>Amount</th>
                      <th>Method</th>
                      <th>Status</th>
                      <th>Reference</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.payments.slice(0, 8).map((payment) => (
                      <tr key={payment.id}>
                        <td>{formatDate(payment.payment_date)}</td>
                        <td>{formatMoney(payment.amount)}</td>
                        <td>{payment.payment_method ?? "Not specified"}</td>
                        <td>
                          <StatusBadge status={payment.status} />
                        </td>
                        <td>{payment.reference_code ?? payment.id.slice(0, 8)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
          <Link className="collections-link" href="/overdue">
            <AlertTriangle size={17} aria-hidden="true" />
            <span>
              <strong>{data.summary.overdue_loan_count} overdue loans</strong> · Review
              balances and prioritize collections
            </span>
            <ArrowUpRight size={17} aria-hidden="true" />
          </Link>
        </>
      ) : null}
    </div>
  );
}
