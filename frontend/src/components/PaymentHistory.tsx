"use client";

import { FormEvent, useEffect, useRef, useState } from "react";

import { useAuth } from "@/components/AuthProvider";
import { EmptyState } from "@/components/EmptyState";
import { Notice } from "@/components/Notice";
import { StatusBadge } from "@/components/StatusBadge";
import { getPayment, listBorrowerLoans, listPayments, reversePayment } from "@/lib/api";
import { formatDate, formatMoney, titleCase } from "@/lib/format";
import type { Borrower, Loan, Payment } from "@/lib/types";

type Props = {
  businessDate: string | null;
  borrowers: Borrower[];
  borrowerId: string;
  loanId: string;
  revision: number;
  onChanged: () => void;
};

export function PaymentHistory({
  businessDate,
  borrowers,
  borrowerId,
  loanId,
  revision,
  onChanged
}: Props) {
  const { token, user } = useAuth();
  const [rows, setRows] = useState<Payment[]>([]);
  const [offset, setOffset] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<Payment | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const borrowerName = (id: string) =>
    borrowers.find((b) => b.id === id)?.full_name ?? id;

  useEffect(() => {
    setOffset(0);
    setSelected(null);
    setMessage(null);
  }, [borrowerId, loanId]);

  useEffect(() => {
    if (!token) return;
    let cancelled = false;
    setLoading(true);
    setError(null);
    listPayments(token, { borrowerId, loanId, offset })
      .then((payments) => {
        if (!cancelled) setRows(payments);
      })
      .catch((caught) => {
        if (!cancelled)
          setError(
            caught instanceof Error ? caught.message : "Payment history failed to load"
          );
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [token, borrowerId, loanId, offset, revision, refresh]);

  async function openPayment(id: string) {
    if (!token) return;
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      setSelected(await getPayment(token, id));
      heading.current?.focus();
    } catch (caught) {
      setError(
        caught instanceof Error ? caught.message : "Payment details failed to load"
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="panel payment-history" aria-label="Payment history">
      <div className="section-heading">
        <h2>Payment history</h2>
        <p>
          {loanId
            ? "Selected loan"
            : borrowerId
              ? "Selected borrower"
              : "All borrowers"}{" "}
          · Includes reversed payments
        </p>
      </div>
      {error && <Notice tone="error">{error}</Notice>}
      {message && <Notice tone="success">{message}</Notice>}
      <div className="toolbar">
        <button
          type="button"
          className="secondary-button"
          disabled={loading || busy}
          onClick={() => {
            setSelected(null);
            setRefresh((value) => value + 1);
          }}
        >
          Refresh history
        </button>
        <button
          type="button"
          className="secondary-button"
          disabled={offset === 0 || loading || busy}
          onClick={() => setOffset((value) => Math.max(0, value - 25))}
        >
          Previous
        </button>
        <span>Page {offset / 25 + 1}</span>
        <button
          type="button"
          className="secondary-button"
          disabled={rows.length < 25 || loading || busy}
          onClick={() => setOffset((value) => value + 25)}
        >
          Next
        </button>
      </div>
      {loading ? (
        <p role="status">Loading payment history…</p>
      ) : rows.length === 0 ? (
        <EmptyState message="No payments on this page." />
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Borrower</th>
                <th>Payment date</th>
                <th>Amount</th>
                <th>Reference</th>
                <th>Status</th>
                <th>Details</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((payment) => (
                <tr key={payment.id}>
                  <td>{borrowerName(payment.borrower_id)}</td>
                  <td>{formatDate(payment.payment_date)}</td>
                  <td>{formatMoney(payment.amount)}</td>
                  <td>{payment.reference_code ?? "—"}</td>
                  <td>
                    <StatusBadge status={payment.status} />
                  </td>
                  <td>
                    <button
                      type="button"
                      className="secondary-button"
                      disabled={busy}
                      onClick={() => void openPayment(payment.id)}
                      aria-label={`View payment ${payment.reference_code ?? payment.id}`}
                    >
                      View
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <h3 ref={heading} tabIndex={-1}>
        {selected
          ? "Payment details and audit history"
          : "Select a payment to inspect its history"}
      </h3>
      {selected && (
        <div className="payment-history-detail">
          <dl className="detail-list">
            <div>
              <dt>Borrower</dt>
              <dd>{borrowerName(selected.borrower_id)}</dd>
            </div>
            <div>
              <dt>Payment ID</dt>
              <dd className="financial-id">{selected.id}</dd>
            </div>
            <div>
              <dt>Loan ID</dt>
              <dd className="financial-id">{selected.loan_id}</dd>
            </div>
            <div>
              <dt>Amount</dt>
              <dd>{formatMoney(selected.amount)}</dd>
            </div>
            <div>
              <dt>Payment date</dt>
              <dd>
                {formatDate(selected.payment_date)}
                {selected.is_backdated ? " (backdated)" : ""}
              </dd>
            </div>
            <div>
              <dt>Recorded at</dt>
              <dd>{new Date(selected.recorded_at).toLocaleString()}</dd>
            </div>
            <div>
              <dt>Status</dt>
              <dd>
                <StatusBadge status={selected.status} />
              </dd>
            </div>
            <div>
              <dt>Method / reference</dt>
              <dd>
                {selected.payment_method ?? "—"} / {selected.reference_code ?? "—"}
              </dd>
            </div>
            <div>
              <dt>Notes</dt>
              <dd>{selected.notes ?? "—"}</dd>
            </div>
          </dl>
          {selected.correction_of_payment_id && (
            <button
              type="button"
              className="secondary-button"
              disabled={busy}
              onClick={() => void openPayment(selected.correction_of_payment_id!)}
            >
              View original payment
            </button>
          )}
          <div className="table-wrap">
            <table>
              <caption>
                Original allocations
                {selected.status === "reversed"
                  ? " — reversed in full; retained for audit"
                  : ""}
              </caption>
              <thead>
                <tr>
                  <th>Component</th>
                  <th>Amount</th>
                  <th>Obligation ID</th>
                </tr>
              </thead>
              <tbody>
                {selected.allocations.map((allocation) => (
                  <tr key={allocation.id}>
                    <td>{titleCase(allocation.allocation_type)}</td>
                    <td>{formatMoney(allocation.amount)}</td>
                    <td className="financial-id">
                      {allocation.schedule_item_id ?? allocation.late_charge_id}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {selected.reversal && (
            <div className="reversal-summary">
              <h4>Reversal recorded</h4>
              <p>
                By {selected.reversal.reversed_by_name} on{" "}
                {new Date(selected.reversal.created_at).toLocaleString()}. Effective{" "}
                {formatDate(selected.reversal.effective_date)}.
              </p>
              <p className="preserve-whitespace">{selected.reversal.reason}</p>
              {selected.reversal.replacement_payment_id && (
                <button
                  type="button"
                  className="secondary-button"
                  disabled={busy}
                  onClick={() =>
                    void openPayment(selected.reversal!.replacement_payment_id!)
                  }
                >
                  View replacement payment
                </button>
              )}
            </div>
          )}
          {user?.role === "admin" && selected.status === "recorded" && businessDate && (
            <ReversalForm
              businessDate={businessDate}
              key={selected.id}
              payment={selected}
              borrowers={borrowers}
              onBusy={setBusy}
              onSuccess={(payment) => {
                setSelected(payment);
                setMessage(
                  payment.reversal?.replacement_payment_id
                    ? "Payment reversed and replacement recorded."
                    : "Payment reversed. Original records preserved."
                );
                setRefresh((value) => value + 1);
                onChanged();
              }}
            />
          )}
        </div>
      )}
    </section>
  );
}

function ReversalForm({
  businessDate,
  payment,
  borrowers,
  onSuccess,
  onBusy
}: {
  businessDate: string;
  payment: Payment;
  borrowers: Borrower[];
  onSuccess: (payment: Payment) => void;
  onBusy: (busy: boolean) => void;
}) {
  const { token } = useAuth();
  const [mode, setMode] = useState("reverse");
  const [borrowerId, setBorrowerId] = useState(payment.borrower_id);
  const [loanId, setLoanId] = useState(payment.loan_id);
  const [loans, setLoans] = useState<Loan[]>([]);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!token || mode !== "correct") return;
    let cancelled = false;
    setLoading(true);
    setLoans([]);
    setError(null);
    listBorrowerLoans(token, borrowerId)
      .then((result) => {
        if (!cancelled)
          setLoans(
            result.filter((loan) =>
              ["active", "overdue", "closed"].includes(loan.status)
            )
          );
      })
      .catch((caught) => {
        if (!cancelled)
          setError(caught instanceof Error ? caught.message : "Loans failed to load");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [token, borrowerId, mode]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token || !confirmed || saving) return;
    const form = new FormData(event.currentTarget);
    const reason = String(form.get("reason") ?? "").trim();
    if (!reason) {
      setError("Enter a reason for this reversal.");
      return;
    }
    setSaving(true);
    onBusy(true);
    setError(null);
    try {
      const result = await reversePayment(token, payment.id, {
        reason,
        ...(mode === "correct"
          ? {
              replacement: {
                borrower_id: borrowerId,
                loan_id: loanId,
                amount: String(form.get("amount")),
                payment_date: String(form.get("payment_date")),
                payment_method: String(form.get("payment_method") ?? "").trim() || null,
                reference_code: String(form.get("reference_code") ?? "").trim() || null,
                notes: String(form.get("notes") ?? "").trim() || null
              }
            }
          : {})
      });
      onSuccess(result);
    } catch (caught) {
      setError(
        caught instanceof Error
          ? caught.message
          : "Reversal failed. Refresh the payment history before retrying."
      );
      setConfirmed(false);
    } finally {
      setSaving(false);
      onBusy(false);
    }
  }

  return (
    <form className="form-panel reversal-form" onSubmit={submit}>
      <h4>Reverse or correct payment</h4>
      <p>
        This reverses the full {formatMoney(payment.amount)} payment today. Later
        payments keep their original allocations. Balances, loan status, and applicable
        late charges are updated. The original payment remains in the history.
      </p>
      {error && <Notice tone="error">{error}</Notice>}
      <fieldset disabled={saving} onChange={() => setConfirmed(false)}>
        <legend>Correction details</legend>
        <label>
          <span>Action</span>
          <select value={mode} onChange={(event) => setMode(event.target.value)}>
            <option value="reverse">Reverse only</option>
            <option value="correct">Reverse and record replacement</option>
          </select>
        </label>
        <label>
          <span>Reason (required)</span>
          <textarea name="reason" required maxLength={2000} rows={3} />
        </label>
        {mode === "correct" && (
          <>
            <p>
              The reversal and replacement are saved together. If the replacement is
              invalid, neither change is saved. The replacement is allocated against
              today’s balances; its payment date remains visible for audit.
            </p>
            <div className="field-grid">
              <label>
                <span>Replacement borrower</span>
                <select
                  value={borrowerId}
                  required
                  onChange={(event) => {
                    setBorrowerId(event.target.value);
                    setLoanId("");
                  }}
                >
                  {borrowers.map((borrower) => (
                    <option key={borrower.id} value={borrower.id}>
                      {borrower.full_name}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                <span>Replacement loan</span>
                <select
                  value={loanId}
                  required
                  disabled={loading}
                  onChange={(event) => setLoanId(event.target.value)}
                >
                  <option value="">{loading ? "Loading loans…" : "Select loan"}</option>
                  {loans.map((loan) => (
                    <option key={loan.id} value={loan.id}>
                      {formatMoney(loan.principal_amount)} · {loan.status} ·{" "}
                      {loan.id.slice(0, 8)}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                <span>Replacement amount</span>
                <input
                  name="amount"
                  defaultValue={payment.amount}
                  type="number"
                  inputMode="decimal"
                  min="0.01"
                  step="0.01"
                  required
                />
              </label>
              <label>
                <span>Replacement payment date</span>
                <input
                  name="payment_date"
                  type="date"
                  defaultValue={payment.payment_date}
                  max={businessDate}
                  required
                />
              </label>
              <label>
                <span>Replacement method</span>
                <input
                  name="payment_method"
                  defaultValue={payment.payment_method ?? ""}
                />
              </label>
              <label>
                <span>Replacement reference</span>
                <input
                  name="reference_code"
                  defaultValue={payment.reference_code ?? ""}
                />
              </label>
            </div>
            <label>
              <span>Replacement notes</span>
              <textarea name="notes" defaultValue={payment.notes ?? ""} rows={2} />
            </label>
          </>
        )}
      </fieldset>
      <label className="confirmation-check">
        <input
          type="checkbox"
          checked={confirmed}
          disabled={saving}
          required
          onChange={(event) => setConfirmed(event.target.checked)}
        />
        <span>I have checked the payment, reason, and any replacement details.</span>
      </label>
      <button
        type="submit"
        className="primary-button"
        disabled={
          saving ||
          !confirmed ||
          (mode === "correct" &&
            (loading || !loanId || !loans.some((loan) => loan.id === loanId)))
        }
      >
        {saving
          ? "Saving correction…"
          : mode === "correct"
            ? "Confirm reversal and replacement"
            : "Confirm reversal"}
      </button>
    </form>
  );
}
