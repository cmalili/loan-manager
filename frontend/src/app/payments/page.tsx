"use client";

import { FormEvent, useEffect, useMemo, useState } from "react";
import { ReceiptText } from "lucide-react";

import { useAuth } from "@/components/AuthProvider";
import { EmptyState } from "@/components/EmptyState";
import { Notice } from "@/components/Notice";
import { PageHeader } from "@/components/PageHeader";
import { PaymentHistory } from "@/components/PaymentHistory";
import { ProtectedPage } from "@/components/ProtectedPage";
import { StatusBadge } from "@/components/StatusBadge";
import {
  getPaymentContext,
  listBorrowerLoans,
  listBorrowers,
  listLoanSchedule,
  recordPayment
} from "@/lib/api";
import { formatDate, formatMoney, titleCase, todayIsoDate } from "@/lib/format";
import type { Borrower, Loan, Payment, RepaymentScheduleItem } from "@/lib/types";

export default function PaymentsPage() {
  return (
    <ProtectedPage>
      <PaymentsContent />
    </ProtectedPage>
  );
}

function PaymentsContent() {
  const { token, user } = useAuth();
  const [borrowers, setBorrowers] = useState<Borrower[]>([]);
  const [loans, setLoans] = useState<Loan[]>([]);
  const [selectedBorrowerId, setSelectedBorrowerId] = useState("");
  const [selectedLoanId, setSelectedLoanId] = useState("");
  const [scheduleItems, setScheduleItems] = useState<RepaymentScheduleItem[]>([]);
  const [lastPayment, setLastPayment] = useState<Payment | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [isScheduleLoading, setIsScheduleLoading] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);
  const [businessDate, setBusinessDate] = useState<string | null>(null);

  useEffect(() => {
    if (!token) {
      return;
    }
    const authToken = token;

    async function loadBorrowers() {
      setIsLoading(true);
      setError(null);
      try {
        const [result, context] = await Promise.all([
          listBorrowers(authToken),
          getPaymentContext(authToken)
        ]);
        setBorrowers(result);
        setBusinessDate(context.business_date);
      } catch (caught) {
        setError(caught instanceof Error ? caught.message : "Borrowers load failed");
      } finally {
        setIsLoading(false);
      }
    }

    void loadBorrowers();
  }, [token]);

  const selectedLoan = useMemo(
    () => loans.find((loan) => loan.id === selectedLoanId) ?? null,
    [loans, selectedLoanId]
  );
  const selectedBorrower = useMemo(
    () => borrowers.find((borrower) => borrower.id === selectedBorrowerId) ?? null,
    [borrowers, selectedBorrowerId]
  );

  useEffect(() => {
    if (!token || !selectedLoanId) {
      setScheduleItems([]);
      return;
    }
    const authToken = token;
    const loanId = selectedLoanId;
    let cancelled = false;

    async function loadSchedule() {
      setIsScheduleLoading(true);
      try {
        const items = await listLoanSchedule(authToken, loanId);
        if (!cancelled) setScheduleItems(items);
      } catch (caught) {
        if (!cancelled) {
          setScheduleItems([]);
          setError(caught instanceof Error ? caught.message : "Schedule load failed");
        }
      } finally {
        if (!cancelled) setIsScheduleLoading(false);
      }
    }

    void loadSchedule();
    return () => {
      cancelled = true;
    };
  }, [selectedLoanId, token, revision]);

  useEffect(() => {
    if (!token || !selectedBorrowerId) return;
    let cancelled = false;
    listBorrowerLoans(token, selectedBorrowerId)
      .then((result) => {
        if (!cancelled) setLoans(result.filter((loan) => loan.status !== "cancelled"));
      })
      .catch((caught) => {
        if (!cancelled)
          setError(
            caught instanceof Error ? caught.message : "Loan history load failed"
          );
      });
    return () => {
      cancelled = true;
    };
  }, [token, selectedBorrowerId, revision]);

  function handleBorrowerChange(borrowerId: string) {
    setSelectedBorrowerId(borrowerId);
    setSelectedLoanId("");
    setLoans([]);

    setLastPayment(null);
  }

  async function handleRecordPayment(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token || !user) {
      return;
    }

    const formElement = event.currentTarget;
    const form = new FormData(formElement);
    setIsSaving(true);
    setError(null);
    setSuccess(null);
    setLastPayment(null);

    try {
      const payment = await recordPayment(token, {
        loan_id: String(form.get("loan_id") ?? ""),
        borrower_id: selectedBorrowerId,
        recorded_by_user_id: user.id,
        amount: String(form.get("amount") ?? ""),
        payment_date: String(form.get("payment_date") ?? todayIsoDate()),
        payment_method: emptyToNull(form.get("payment_method")),
        reference_code: emptyToNull(form.get("reference_code")),
        notes: emptyToNull(form.get("notes"))
      });
      setLastPayment(payment);
      setSuccess("Payment recorded");
      setRevision((value) => value + 1);
      formElement.reset();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Payment recording failed");
    } finally {
      setIsSaving(false);
    }
  }

  return (
    <div className="page-stack">
      <PageHeader
        eyebrow="Workspace"
        title="Payments"
        description="Record repayments and see how each payment is allocated."
      />

      {error ? <Notice tone="error">{error}</Notice> : null}
      {success ? <Notice tone="success">{success}</Notice> : null}

      <div className="payment-workbench">
        <section className="two-column-layout payments-branch-desk">
          <section className="panel payments-selector-panel">
            <div className="section-heading">
              <h2>Payment details</h2>
              <p>{isLoading ? "Loading borrowers" : "Select the payment target"}</p>
            </div>

            <div className="payments-desk-selectors">
              <label>
                <span>Borrower</span>
                <select
                  form="payment-record-form"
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
                <span>Loan</span>
                <select
                  disabled={loans.length === 0}
                  form="payment-record-form"
                  name="loan_id"
                  onChange={(event) => setSelectedLoanId(event.target.value)}
                  required
                  value={selectedLoanId}
                >
                  <option value="">{isLoading ? "Loading" : "Select loan"}</option>
                  {loans.map((loan) => (
                    <option key={loan.id} value={loan.id}>
                      {formatMoney(loan.principal_amount)} - {loan.status}
                    </option>
                  ))}
                </select>
              </label>
            </div>

            {selectedBorrower ? (
              <div className="detail-list">
                <div>
                  <span>Borrower</span>
                  <strong>{selectedBorrower.full_name}</strong>
                </div>
                <div>
                  <span>Status</span>
                  <StatusBadge status={selectedBorrower.status} />
                </div>
                <div>
                  <span>Phone</span>
                  <strong>{selectedBorrower.phone_number ?? "Not provided"}</strong>
                </div>
                <div>
                  <span>Open loans</span>
                  <strong>{loans.length}</strong>
                </div>
              </div>
            ) : (
              <EmptyState message="Choose a borrower to load available loans." />
            )}
          </section>

          <section className="panel payments-loan-summary-panel">
            <div className="section-heading">
              <h2>Selected loan</h2>
              <p>{selectedLoan ? "Payment target" : "No loan selected"}</p>
            </div>

            {!selectedLoan ? (
              <EmptyState message="Select a borrower and loan." />
            ) : (
              <>
                <div className="detail-list payments-loan-summary">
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
                    <strong>{titleCase(selectedLoan.repayment_frequency)}</strong>
                  </div>
                  <div>
                    <span>Rate</span>
                    <strong>{selectedLoan.periodic_interest_rate}%</strong>
                  </div>
                  <div>
                    <span>Term</span>
                    <strong>{selectedLoan.term_length}</strong>
                  </div>
                  <div>
                    <span>Grace period</span>
                    <strong>{selectedLoan.grace_period_days} days</strong>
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

                <div className="schedule-preview">
                  <div className="mock-section-heading">
                    <h3>Repayment schedule</h3>
                    <span>
                      {isScheduleLoading
                        ? "Loading schedule"
                        : `${scheduleItems.length} installments`}
                    </span>
                  </div>
                  {scheduleItems.length === 0 && !isScheduleLoading ? (
                    <EmptyState message="No repayment schedule available for this loan." />
                  ) : (
                    <div className="table-wrap schedule-table-wrap">
                      <table>
                        <thead>
                          <tr>
                            <th>No.</th>
                            <th>Due date</th>
                            <th>Principal</th>
                            <th>Interest</th>
                            <th>Status</th>
                          </tr>
                        </thead>
                        <tbody>
                          {scheduleItems.slice(0, 5).map((item) => (
                            <tr key={item.id}>
                              <td>{item.installment_number}</td>
                              <td>{formatDate(item.due_date)}</td>
                              <td>{formatMoney(item.principal_due)}</td>
                              <td>{formatMoney(item.interest_due)}</td>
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
              </>
            )}
          </section>
        </section>

        <section className="two-column-layout payments-recording-workflow">
          <form
            className="panel form-panel payments-entry-panel"
            id="payment-record-form"
            onSubmit={handleRecordPayment}
          >
            <div className="section-heading">
              <h2>Record payment</h2>
              <p>
                Payments settle late charges, interest, and principal in that order.
              </p>
            </div>

            <div className="field-grid">
              <label>
                <span>Amount</span>
                <input
                  inputMode="decimal"
                  min="0.01"
                  name="amount"
                  required
                  step="0.01"
                  type="number"
                />
              </label>

              <label>
                <span>Payment date</span>
                <input
                  key={businessDate}
                  defaultValue={businessDate ?? ""}
                  max={businessDate ?? undefined}
                  disabled={!businessDate}
                  name="payment_date"
                  required
                  type="date"
                />
              </label>
            </div>

            <div className="field-grid">
              <label>
                <span>Method</span>
                <input name="payment_method" placeholder="Cash" />
              </label>

              <label>
                <span>Reference</span>
                <input name="reference_code" />
              </label>
            </div>

            <label>
              <span>Notes</span>
              <textarea name="notes" rows={3} />
            </label>

            <button
              className="primary-button"
              disabled={isSaving || !selectedLoan || !businessDate}
              type="submit"
            >
              <ReceiptText aria-hidden="true" size={16} />
              {isSaving ? "Recording" : "Record payment"}
            </button>
          </form>

          <section className="panel payments-allocation-panel">
            <div className="section-heading">
              <h2>Payment allocation</h2>
              <p>
                {lastPayment
                  ? `${formatMoney(lastPayment.amount)} recorded`
                  : "After recording a payment"}
              </p>
            </div>

            {!lastPayment ? (
              <EmptyState message="Record a payment to see how it was allocated." />
            ) : (
              <div className="payments-allocation-result">
                <div className="detail-list payments-payment-summary">
                  <div>
                    <span>Payment date</span>
                    <strong>{formatDate(lastPayment.payment_date)}</strong>
                  </div>
                  <div>
                    <span>Status</span>
                    <StatusBadge status={lastPayment.status} />
                  </div>
                  <div>
                    <span>Backdated</span>
                    <strong>{lastPayment.is_backdated ? "Yes" : "No"}</strong>
                  </div>
                </div>

                {lastPayment.allocations.length === 0 ? (
                  <EmptyState message="No allocation details were returned for this payment." />
                ) : (
                  <div className="table-wrap payments-allocation-table">
                    <table>
                      <thead>
                        <tr>
                          <th>Type</th>
                          <th>Amount</th>
                          <th>Target</th>
                        </tr>
                      </thead>
                      <tbody>
                        {lastPayment.allocations.map((allocation) => (
                          <tr key={allocation.id}>
                            <td>{titleCase(allocation.allocation_type)}</td>
                            <td>{formatMoney(allocation.amount)}</td>
                            <td>
                              {allocation.late_charge_id
                                ? "Late charge"
                                : "Installment"}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            )}
          </section>
        </section>
      </div>
      <PaymentHistory
        businessDate={businessDate}
        borrowers={borrowers}
        borrowerId={selectedBorrowerId}
        loanId={selectedLoanId}
        revision={revision}
        onChanged={() => {
          setLastPayment(null);
          setSuccess(null);
          setRevision((value) => value + 1);
        }}
      />
    </div>
  );
}

function emptyToNull(value: FormDataEntryValue | null): string | null {
  const text = String(value ?? "").trim();
  return text.length > 0 ? text : null;
}
