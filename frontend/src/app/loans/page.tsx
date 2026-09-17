"use client";

import { FormEvent, useEffect, useState } from "react";
import { Banknote, CalendarDays, Plus, X } from "lucide-react";

import { useAuth } from "@/components/AuthProvider";
import { EmptyState } from "@/components/EmptyState";
import { Notice } from "@/components/Notice";
import { PageHeader } from "@/components/PageHeader";
import { ProtectedPage } from "@/components/ProtectedPage";
import { StatusBadge } from "@/components/StatusBadge";
import {
  createLoan,
  listBorrowerLoans,
  listBorrowers,
  listLoanSchedule
} from "@/lib/api";
import { formatDate, formatMoney, todayIsoDate } from "@/lib/format";
import type { Borrower, Loan, RepaymentScheduleItem } from "@/lib/types";

export default function LoansPage() {
  return (
    <ProtectedPage>
      <LoansContent />
    </ProtectedPage>
  );
}

function LoansContent() {
  const { token, user } = useAuth();
  const [borrowers, setBorrowers] = useState<Borrower[]>([]);
  const [borrowerLoans, setBorrowerLoans] = useState<Loan[]>([]);
  const [selectedBorrowerId, setSelectedBorrowerId] = useState("");
  const [selectedLoanId, setSelectedLoanId] = useState("");
  const [scheduleItems, setScheduleItems] = useState<RepaymentScheduleItem[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [isScheduleLoading, setIsScheduleLoading] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [isCreateOpen, setIsCreateOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  useEffect(() => {
    if (!token) {
      return;
    }
    const authToken = token;

    async function loadBorrowers() {
      setIsLoading(true);
      setError(null);
      try {
        const result = await listBorrowers(authToken);
        setBorrowers(result);
        if (result[0]) {
          setSelectedBorrowerId(result[0].id);
          const loans = await listBorrowerLoans(authToken, result[0].id);
          setBorrowerLoans(loans);
          setSelectedLoanId(loans[0]?.id ?? "");
        }
      } catch (caught) {
        setError(caught instanceof Error ? caught.message : "Borrowers load failed");
      } finally {
        setIsLoading(false);
      }
    }

    void loadBorrowers();
  }, [token]);

  const selectedLoan = borrowerLoans.find((loan) => loan.id === selectedLoanId) ?? null;

  useEffect(() => {
    if (!token || !selectedLoanId) {
      setScheduleItems([]);
      return;
    }
    const authToken = token;
    const loanId = selectedLoanId;

    async function loadSchedule() {
      setIsScheduleLoading(true);
      try {
        setScheduleItems(await listLoanSchedule(authToken, loanId));
      } catch (caught) {
        setScheduleItems([]);
        setError(caught instanceof Error ? caught.message : "Schedule load failed");
      } finally {
        setIsScheduleLoading(false);
      }
    }

    void loadSchedule();
  }, [selectedLoanId, token]);

  async function handleBorrowerChange(borrowerId: string) {
    setSelectedBorrowerId(borrowerId);
    setBorrowerLoans([]);
    setSelectedLoanId("");
    if (!token || !borrowerId) {
      return;
    }

    try {
      const loans = await listBorrowerLoans(token, borrowerId);
      setBorrowerLoans(loans);
      setSelectedLoanId(loans[0]?.id ?? "");
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Loan history load failed");
    }
  }

  async function handleCreateLoan(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token || !user) {
      return;
    }

    const formElement = event.currentTarget;
    const form = new FormData(formElement);
    setIsSaving(true);
    setError(null);
    setSuccess(null);

    try {
      const loan = await createLoan(token, {
        borrower_id: String(form.get("borrower_id") ?? ""),
        created_by_user_id: user.id,
        principal_amount: String(form.get("principal_amount") ?? ""),
        repayment_frequency: String(form.get("repayment_frequency") ?? "weekly") as
          | "weekly"
          | "monthly",
        term_length: Number(form.get("term_length") ?? 1),
        start_date: String(form.get("start_date") ?? todayIsoDate()),
        status: String(form.get("status") ?? "draft") as "draft" | "active",
        grace_period_days: 7,
        notes: emptyToNull(form.get("notes"))
      });
      setSuccess("Loan created");
      setIsCreateOpen(false);
      if (loan.borrower_id === selectedBorrowerId) {
        setBorrowerLoans((current) => [loan, ...current]);
        setSelectedLoanId(loan.id);
      }
      formElement.reset();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Loan creation failed");
    } finally {
      setIsSaving(false);
    }
  }

  return (
    <div className="page-stack">
      <PageHeader
        eyebrow="Workspace"
        title="Loans"
        description="Create loans and review their terms and repayment schedules."
        actions={
          <button
            className="primary-button"
            onClick={() => setIsCreateOpen(true)}
            type="button"
          >
            <Plus size={15} />
            New loan
          </button>
        }
      />

      {error ? <Notice tone="error">{error}</Notice> : null}
      {success ? <Notice tone="success">{success}</Notice> : null}

      <section
        className={`workspace-frame loan-workspace ${isCreateOpen ? "has-inspector" : ""}`}
      >
        <aside className="workspace-list-pane">
          <div className="pane-heading">
            <div>
              <span>Portfolio</span>
              <strong>Borrower loans</strong>
            </div>
            <span className="count-badge">{borrowerLoans.length}</span>
          </div>
          <div className="pane-filter">
            <label>
              <span>Borrower</span>
              <select
                onChange={(event) => void handleBorrowerChange(event.target.value)}
                value={selectedBorrowerId}
              >
                <option value="">Select borrower</option>
                {borrowers.map((borrower) => (
                  <option key={borrower.id} value={borrower.id}>
                    {borrower.full_name}
                  </option>
                ))}
              </select>
            </label>
          </div>
          {borrowerLoans.length === 0 ? (
            <EmptyState message="No loans for this borrower." />
          ) : (
            <div className="record-list loan-queue">
              {borrowerLoans.map((loan) => (
                <button
                  className={
                    loan.id === selectedLoanId
                      ? "record-row selected-card"
                      : "record-row"
                  }
                  key={loan.id}
                  onClick={() => setSelectedLoanId(loan.id)}
                  type="button"
                >
                  <div className="record-icon">
                    <CalendarDays size={16} />
                  </div>
                  <div>
                    <strong>{formatMoney(loan.principal_amount)}</strong>
                    <span>
                      {formatDate(loan.start_date)} · {loan.repayment_frequency}
                    </span>
                  </div>
                  <StatusBadge status={loan.status} />
                </button>
              ))}
            </div>
          )}
        </aside>

        <section className="workspace-document loan-document">
          <div className="section-heading">
            <div>
              <p className="pane-kicker">Loan workspace</p>
              <h2>
                {selectedLoan
                  ? formatMoney(selectedLoan.principal_amount)
                  : "No loan selected"}
              </h2>
            </div>
            {selectedLoan ? <StatusBadge status={selectedLoan.status} /> : null}
          </div>

          {!selectedLoan ? (
            <EmptyState message="Select a loan to view details." />
          ) : (
            <div className="detail-list loan-detail-grid">
              <div>
                <span>Principal</span>
                <strong>{formatMoney(selectedLoan.principal_amount)}</strong>
              </div>
              <div>
                <span>Status</span>
                <StatusBadge status={selectedLoan.status} />
              </div>
              <div>
                <span>Frequency</span>
                <strong>{selectedLoan.repayment_frequency}</strong>
              </div>
              <div>
                <span>Periodic rate</span>
                <strong>{selectedLoan.periodic_interest_rate}%</strong>
              </div>
              <div>
                <span>Start</span>
                <strong>{formatDate(selectedLoan.start_date)}</strong>
              </div>
              <div>
                <span>End</span>
                <strong>{formatDate(selectedLoan.end_date)}</strong>
              </div>
            </div>
          )}
          <div className="document-section">
            <div className="document-section-heading">
              <h3>Repayment schedule</h3>
              <span>
                {isScheduleLoading
                  ? "Loading schedule"
                  : `${scheduleItems.length} installments`}
              </span>
            </div>

            {scheduleItems.length === 0 && !isScheduleLoading ? (
              <EmptyState message="No schedule rows returned for the selected loan." />
            ) : (
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>No.</th>
                      <th>Due date</th>
                      <th>Principal due</th>
                      <th>Interest due</th>
                      <th>Principal paid</th>
                      <th>Interest paid</th>
                      <th>Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {scheduleItems.map((item) => (
                      <tr key={item.id}>
                        <td>{item.installment_number}</td>
                        <td>{formatDate(item.due_date)}</td>
                        <td>{formatMoney(item.principal_due)}</td>
                        <td>{formatMoney(item.interest_due)}</td>
                        <td>{formatMoney(item.principal_paid)}</td>
                        <td>{formatMoney(item.interest_paid)}</td>
                        <td>
                          <StatusBadge status={item.status} />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </section>

        {isCreateOpen ? (
          <aside className="workspace-inspector">
            <div className="inspector-heading">
              <div>
                <span>Origination</span>
                <h2>Create loan</h2>
              </div>
              <button
                className="subtle-icon-button"
                onClick={() => setIsCreateOpen(false)}
                type="button"
                aria-label="Close loan form"
              >
                <X size={16} />
              </button>
            </div>
            <form className="form-panel" onSubmit={handleCreateLoan}>
              <label>
                <span>Borrower</span>
                <select
                  name="borrower_id"
                  onChange={(event) => void handleBorrowerChange(event.target.value)}
                  required
                  value={selectedBorrowerId}
                >
                  <option value="">Select borrower</option>
                  {borrowers.map((borrower) => (
                    <option key={borrower.id} value={borrower.id}>
                      {borrower.full_name}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                <span>Principal amount</span>
                <input
                  inputMode="decimal"
                  min="0.01"
                  name="principal_amount"
                  required
                  step="0.01"
                  type="number"
                />
              </label>
              <div className="field-grid">
                <label>
                  <span>Frequency</span>
                  <select name="repayment_frequency" required>
                    <option value="weekly">Weekly, 8%</option>
                    <option value="monthly">Monthly, 30%</option>
                  </select>
                </label>
                <label>
                  <span>Term</span>
                  <input min="1" name="term_length" required type="number" />
                </label>
              </div>
              <div className="field-grid">
                <label>
                  <span>Start date</span>
                  <input
                    defaultValue={todayIsoDate()}
                    name="start_date"
                    required
                    type="date"
                  />
                </label>
                <label>
                  <span>Status</span>
                  <select name="status" required>
                    <option value="draft">Draft</option>
                    <option value="active">Active</option>
                  </select>
                </label>
              </div>
              <label>
                <span>Notes</span>
                <textarea name="notes" rows={3} />
              </label>
              <button className="primary-button" disabled={isSaving} type="submit">
                <Banknote size={15} />
                {isSaving ? "Creating" : "Create loan"}
              </button>
            </form>
          </aside>
        ) : null}
      </section>
    </div>
  );
}

function emptyToNull(value: FormDataEntryValue | null): string | null {
  const text = String(value ?? "").trim();
  return text.length > 0 ? text : null;
}
