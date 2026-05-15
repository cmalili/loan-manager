"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  CalendarClock,
  ClipboardList,
  Mail,
  Phone,
  RotateCw
} from "lucide-react";

import { useAuth } from "@/components/AuthProvider";
import { EmptyState } from "@/components/EmptyState";
import { Notice } from "@/components/Notice";
import { PageHeader } from "@/components/PageHeader";
import { ProtectedPage } from "@/components/ProtectedPage";
import { StatusBadge } from "@/components/StatusBadge";
import { listOverdueLoans } from "@/lib/api";
import { formatDate, formatMoney, todayIsoDate } from "@/lib/format";
import type { OverdueLoan } from "@/lib/types";

export default function OverduePage() {
  return (
    <ProtectedPage>
      <OverdueContent />
    </ProtectedPage>
  );
}

function OverdueContent() {
  const { token } = useAuth();
  const [asOfDate, setAsOfDate] = useState(todayIsoDate());
  const [rows, setRows] = useState<OverdueLoan[]>([]);
  const [selectedLoanId, setSelectedLoanId] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const refreshOverdue = useCallback(async () => {
    if (!token) {
      return;
    }
    setIsLoading(true);
    setError(null);
    try {
      const overdueRows = await listOverdueLoans(token, asOfDate);
      setRows(overdueRows);
      setSelectedLoanId((currentLoanId) => {
        if (overdueRows.length === 0) {
          return null;
        }
        return overdueRows.some((row) => row.loan_id === currentLoanId)
          ? currentLoanId
          : overdueRows[0].loan_id;
      });
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Overdue load failed");
    } finally {
      setIsLoading(false);
    }
  }, [asOfDate, token]);

  useEffect(() => {
    void refreshOverdue();
  }, [refreshOverdue]);

  const selectedLoan = useMemo(() => {
    if (!selectedLoanId) {
      return rows[0] ?? null;
    }
    return rows.find((row) => row.loan_id === selectedLoanId) ?? rows[0] ?? null;
  }, [rows, selectedLoanId]);

  return (
    <div className="page-stack">
      <PageHeader
        eyebrow="Collections"
        title="Overdue Loans"
        actions={
          <div className="toolbar">
            <input
              aria-label="As of date"
              onChange={(event) => setAsOfDate(event.target.value)}
              type="date"
              value={asOfDate}
            />
            <button className="secondary-button" onClick={refreshOverdue} type="button">
              <RotateCw aria-hidden="true" size={16} />
              Refresh
            </button>
          </div>
        }
      />

      {error ? <Notice tone="error">{error}</Notice> : null}

      {rows.length === 0 && !isLoading ? (
        <section className="panel">
          <EmptyState message="No overdue loans for the selected date." />
        </section>
      ) : null}

      {rows.length > 0 ? (
        <>
          <section className="collections-strip" aria-label="Collections summary">
            <article className="metric-card">
              <div className="metric-icon">
                <AlertTriangle aria-hidden="true" size={20} />
              </div>
              <div>
                <p>Queue size</p>
                <strong>{rows.length}</strong>
                <span>{isLoading ? "Refreshing" : "Loans requiring review"}</span>
              </div>
            </article>
            <article className="metric-card">
              <div className="metric-icon">
                <CalendarClock aria-hidden="true" size={20} />
              </div>
              <div>
                <p>Selected days</p>
                <strong>{selectedLoan?.days_overdue ?? 0}</strong>
                <span>Days overdue</span>
              </div>
            </article>
            <article className="metric-card">
              <div className="metric-icon">
                <ClipboardList aria-hidden="true" size={20} />
              </div>
              <div>
                <p>Selected total</p>
                <strong>{formatMoney(selectedLoan?.total_overdue_balance)}</strong>
                <span>Backend overdue balance</span>
              </div>
            </article>
          </section>

          <section className="overdue-workspace" aria-label="Collections workspace">
            <div className="panel overdue-queue-panel">
              <div className="section-heading">
                <h2>Collections Queue</h2>
                <p>Select a loan to review the read-only overdue position.</p>
              </div>

              <div className="overdue-queue-list" role="list">
                {rows.map((row) => {
                  const isSelected = selectedLoan?.loan_id === row.loan_id;
                  const priority = getPriority(row.days_overdue);

                  return (
                    <button
                      aria-pressed={isSelected}
                      className={`overdue-queue-item ${isSelected ? "is-selected" : ""}`}
                      key={row.loan_id}
                      onClick={() => setSelectedLoanId(row.loan_id)}
                      type="button"
                    >
                      <span className="overdue-queue-item-main">
                        <span className="row-title">
                          <AlertTriangle aria-hidden="true" size={16} />
                          {row.borrower_name}
                        </span>
                        <span className="overdue-queue-item-meta">
                          {formatDate(row.earliest_overdue_due_date)} -{" "}
                          {row.overdue_installment_count} installments
                        </span>
                      </span>
                      <span
                        className={`overdue-priority overdue-priority-${priority.tone}`}
                      >
                        {priority.label}
                      </span>
                      <span className="overdue-queue-total">
                        {formatMoney(row.total_overdue_balance)}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="panel overdue-detail-panel">
              <div className="section-heading">
                <h2>Selected Loan</h2>
                <p>
                  {selectedLoan
                    ? "Read-only overdue balance summary"
                    : "No loan selected"}
                </p>
              </div>

              {selectedLoan ? (
                <>
                  <div className="overdue-detail-header">
                    <div>
                      <p className="eyebrow">Borrower</p>
                      <h3>{selectedLoan.borrower_name}</h3>
                    </div>
                    <StatusBadge status={selectedLoan.loan_status} />
                  </div>

                  <dl className="detail-list overdue-detail-list">
                    <div>
                      <dt>Days overdue</dt>
                      <dd>{selectedLoan.days_overdue}</dd>
                    </div>
                    <div>
                      <dt>Earliest due date</dt>
                      <dd>{formatDate(selectedLoan.earliest_overdue_due_date)}</dd>
                    </div>
                    <div>
                      <dt>Regular balance</dt>
                      <dd>{formatMoney(selectedLoan.overdue_regular_balance)}</dd>
                    </div>
                    <div>
                      <dt>Late charge balance</dt>
                      <dd>
                        {formatMoney(selectedLoan.outstanding_late_charge_balance)}
                      </dd>
                    </div>
                    <div>
                      <dt>Total overdue</dt>
                      <dd>{formatMoney(selectedLoan.total_overdue_balance)}</dd>
                    </div>
                  </dl>

                  <div
                    className="overdue-next-actions"
                    aria-label="Next action controls"
                  >
                    <button
                      className="secondary-button overdue-action-button"
                      type="button"
                    >
                      <Phone aria-hidden="true" size={16} />
                      Log call
                    </button>
                    <button
                      className="secondary-button overdue-action-button"
                      type="button"
                    >
                      <Mail aria-hidden="true" size={16} />
                      Send reminder
                    </button>
                    <button
                      className="secondary-button overdue-action-button"
                      type="button"
                    >
                      <CalendarClock aria-hidden="true" size={16} />
                      Schedule follow-up
                    </button>
                    <button
                      className="secondary-button overdue-action-button"
                      type="button"
                    >
                      <ClipboardList aria-hidden="true" size={16} />
                      Add note
                    </button>
                  </div>
                </>
              ) : (
                <EmptyState message="Select an overdue loan to view details." />
              )}
            </div>
          </section>
        </>
      ) : null}
    </div>
  );
}

function getPriority(daysOverdue: number) {
  if (daysOverdue >= 30) {
    return { label: "High priority", tone: "high" };
  }
  if (daysOverdue >= 14) {
    return { label: "Watch closely", tone: "medium" };
  }
  return { label: "Newly overdue", tone: "low" };
}
