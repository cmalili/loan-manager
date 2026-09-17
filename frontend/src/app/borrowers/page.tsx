"use client";

import { FormEvent, useCallback, useEffect, useMemo, useState } from "react";
import { ChevronRight, Plus, RotateCw, Save, UserX, X } from "lucide-react";

import { useAuth } from "@/components/AuthProvider";
import { EmptyState } from "@/components/EmptyState";
import { Notice } from "@/components/Notice";
import { PageHeader } from "@/components/PageHeader";
import { ProtectedPage } from "@/components/ProtectedPage";
import { StatusBadge } from "@/components/StatusBadge";
import {
  createBorrower,
  deactivateBorrower,
  listBorrowerLoans,
  listBorrowers,
  updateBorrower
} from "@/lib/api";
import { formatDate, formatMoney } from "@/lib/format";
import type { Borrower, Loan } from "@/lib/types";

export default function BorrowersPage() {
  return (
    <ProtectedPage>
      <BorrowersContent />
    </ProtectedPage>
  );
}

function BorrowersContent() {
  const { token, user } = useAuth();
  const [borrowers, setBorrowers] = useState<Borrower[]>([]);
  const [selectedBorrowerId, setSelectedBorrowerId] = useState<string | null>(null);
  const [selectedLoans, setSelectedLoans] = useState<Loan[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [isSaving, setIsSaving] = useState(false);
  const [isUpdating, setIsUpdating] = useState(false);
  const [isDeactivating, setIsDeactivating] = useState(false);
  const [isCreateOpen, setIsCreateOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  const refreshBorrowers = useCallback(async () => {
    if (!token) {
      return;
    }
    setIsLoading(true);
    setError(null);
    try {
      setBorrowers(await listBorrowers(token));
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Borrowers load failed");
    } finally {
      setIsLoading(false);
    }
  }, [token]);

  useEffect(() => {
    void refreshBorrowers();
  }, [refreshBorrowers]);

  const selectedBorrower = useMemo(
    () => borrowers.find((borrower) => borrower.id === selectedBorrowerId) ?? null,
    [borrowers, selectedBorrowerId]
  );

  async function handleCreateBorrower(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token) {
      return;
    }

    const formElement = event.currentTarget;
    const form = new FormData(formElement);
    setIsSaving(true);
    setError(null);
    setSuccess(null);

    try {
      const borrower = await createBorrower(token, {
        full_name: String(form.get("full_name") ?? ""),
        phone_number: emptyToNull(form.get("phone_number")),
        external_id_number: emptyToNull(form.get("external_id_number")),
        address: emptyToNull(form.get("address")),
        notes: emptyToNull(form.get("notes")),
        status: "active"
      });
      formElement.reset();
      setBorrowers((current) => [borrower, ...current]);
      setIsCreateOpen(false);
      setSuccess(`Borrower created: ${borrower.full_name}`);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Borrower creation failed");
    } finally {
      setIsSaving(false);
    }
  }

  async function handleUpdateBorrower(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token || !selectedBorrower) {
      return;
    }

    const form = new FormData(event.currentTarget);
    setIsUpdating(true);
    setError(null);
    setSuccess(null);

    try {
      const borrower = await updateBorrower(token, selectedBorrower.id, {
        full_name: String(form.get("full_name") ?? ""),
        phone_number: emptyToNull(form.get("phone_number")),
        external_id_number: emptyToNull(form.get("external_id_number")),
        address: emptyToNull(form.get("address")),
        notes: emptyToNull(form.get("notes")),
        status: String(form.get("status") ?? "active") as "active" | "inactive"
      });
      setBorrowers((current) =>
        current.map((item) => (item.id === borrower.id ? borrower : item))
      );
      setSuccess(`Borrower updated: ${borrower.full_name}`);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Borrower update failed");
    } finally {
      setIsUpdating(false);
    }
  }

  async function handleSelectBorrower(borrowerId: string) {
    if (!token) {
      return;
    }
    setSelectedBorrowerId(borrowerId);
    setError(null);
    try {
      setSelectedLoans(await listBorrowerLoans(token, borrowerId));
    } catch (caught) {
      setSelectedLoans([]);
      setError(caught instanceof Error ? caught.message : "Loan history load failed");
    }
  }

  async function handleDeactivateBorrower() {
    if (!token || !selectedBorrower || selectedBorrower.status === "inactive") {
      return;
    }

    setIsDeactivating(true);
    setError(null);
    setSuccess(null);
    try {
      const borrower = await deactivateBorrower(token, selectedBorrower.id);
      setBorrowers((current) =>
        current.map((item) => (item.id === borrower.id ? borrower : item))
      );
      setSuccess(`Borrower deactivated: ${borrower.full_name}`);
    } catch (caught) {
      setError(
        caught instanceof Error ? caught.message : "Borrower deactivation failed"
      );
    } finally {
      setIsDeactivating(false);
    }
  }

  return (
    <div className="page-stack">
      <PageHeader
        eyebrow="Workspace"
        title="Borrowers"
        description="Create, review, and maintain borrower records and loan history."
        actions={
          <>
            <button
              aria-label="Refresh borrowers"
              className="secondary-button icon-only-button"
              onClick={refreshBorrowers}
              title="Refresh borrowers"
              type="button"
            >
              <RotateCw aria-hidden="true" size={15} />
            </button>
            <button
              className="primary-button"
              onClick={() => setIsCreateOpen(true)}
              type="button"
            >
              <Plus aria-hidden="true" size={15} />
              New borrower
            </button>
          </>
        }
      />

      {error ? <Notice tone="error">{error}</Notice> : null}
      {success ? <Notice tone="success">{success}</Notice> : null}

      <section
        className={`workspace-frame borrower-workspace ${isCreateOpen ? "has-inspector" : ""}`}
      >
        <aside className="workspace-list-pane">
          <div className="pane-heading">
            <div>
              <span>Directory</span>
              <strong>All borrowers</strong>
            </div>
            <span className="count-badge">{isLoading ? "..." : borrowers.length}</span>
          </div>
          {borrowers.length === 0 && !isLoading ? (
            <EmptyState message="No borrowers found." />
          ) : (
            <div className="entity-list">
              {borrowers.map((borrower) => (
                <button
                  className={
                    borrower.id === selectedBorrowerId
                      ? "entity-list-item is-selected"
                      : "entity-list-item"
                  }
                  key={borrower.id}
                  onClick={() => void handleSelectBorrower(borrower.id)}
                  type="button"
                >
                  <span className="entity-avatar" aria-hidden="true">
                    {borrower.full_name.slice(0, 1).toUpperCase()}
                  </span>
                  <span className="entity-list-copy">
                    <strong>{borrower.full_name}</strong>
                    <span>{borrower.phone_number ?? "No phone number"}</span>
                  </span>
                  <StatusBadge status={borrower.status} />
                  <ChevronRight className="entity-chevron" size={14} />
                </button>
              ))}
            </div>
          )}
        </aside>

        <section className="workspace-document borrower-profile-panel">
          <div className="section-heading">
            <div>
              <p className="pane-kicker">Borrower record</p>
              <h2>{selectedBorrower?.full_name ?? "No borrower selected"}</h2>
            </div>
            {selectedBorrower ? <StatusBadge status={selectedBorrower.status} /> : null}
          </div>

          {!selectedBorrower ? (
            <EmptyState message="Choose a borrower to review profile details." />
          ) : (
            <>
              <form
                className="borrower-edit-form"
                key={selectedBorrower.id}
                onSubmit={handleUpdateBorrower}
              >
                <div className="field-grid">
                  <label>
                    <span>Full name</span>
                    <input
                      defaultValue={selectedBorrower.full_name}
                      name="full_name"
                      required
                    />
                  </label>

                  <label>
                    <span>Status</span>
                    <select defaultValue={selectedBorrower.status} name="status">
                      <option value="active">Active</option>
                      <option value="inactive">Inactive</option>
                    </select>
                  </label>
                </div>

                <div className="field-grid">
                  <label>
                    <span>Phone</span>
                    <input
                      defaultValue={selectedBorrower.phone_number ?? ""}
                      name="phone_number"
                    />
                  </label>

                  <label>
                    <span>External ID</span>
                    <input
                      defaultValue={selectedBorrower.external_id_number ?? ""}
                      name="external_id_number"
                    />
                  </label>
                </div>

                <label>
                  <span>Address</span>
                  <input defaultValue={selectedBorrower.address ?? ""} name="address" />
                </label>

                <label>
                  <span>Notes</span>
                  <textarea
                    defaultValue={selectedBorrower.notes ?? ""}
                    name="notes"
                    rows={3}
                  />
                </label>

                <div className="detail-list borrower-profile-grid compact-profile-grid">
                  <div>
                    <span>Created</span>
                    <strong>
                      {formatDate(selectedBorrower.created_at.slice(0, 10))}
                    </strong>
                  </div>
                  <div>
                    <span>Loans</span>
                    <strong>{selectedLoans.length}</strong>
                  </div>
                </div>

                <div className="profile-actions">
                  <button
                    className="secondary-button"
                    disabled={isUpdating}
                    type="submit"
                  >
                    <Save aria-hidden="true" size={16} />
                    {isUpdating ? "Saving" : "Save changes"}
                  </button>
                  <button
                    className="secondary-button danger-button"
                    disabled={isDeactivating || selectedBorrower.status === "inactive"}
                    onClick={handleDeactivateBorrower}
                    type="button"
                  >
                    <UserX aria-hidden="true" size={16} />
                    {isDeactivating ? "Deactivating" : "Deactivate borrower"}
                  </button>
                </div>
              </form>
            </>
          )}
          <div className="document-section">
            <div className="document-section-heading">
              <h3>Loan history</h3>
              <span>{selectedLoans.length} records</span>
            </div>

            {!selectedBorrower ? (
              <EmptyState message="Choose a borrower to view loan history." />
            ) : selectedLoans.length === 0 ? (
              <EmptyState message="No loans found for this borrower." />
            ) : (
              <div className="table-wrap compact-table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>Start</th>
                      <th>Principal</th>
                      <th>Frequency</th>
                      <th>Status</th>
                      <th>End</th>
                    </tr>
                  </thead>
                  <tbody>
                    {selectedLoans.map((loan) => (
                      <tr key={loan.id}>
                        <td>{formatDate(loan.start_date)}</td>
                        <td>{formatMoney(loan.principal_amount)}</td>
                        <td>{loan.repayment_frequency}</td>
                        <td>
                          <StatusBadge status={loan.status} />
                        </td>
                        <td>{formatDate(loan.end_date)}</td>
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
                <span>New record</span>
                <h2>Create borrower</h2>
              </div>
              <button
                aria-label="Close new borrower form"
                className="subtle-icon-button"
                onClick={() => setIsCreateOpen(false)}
                type="button"
              >
                <X size={16} />
              </button>
            </div>
            <form className="form-panel" onSubmit={handleCreateBorrower}>
              <label>
                <span>Full name</span>
                <input name="full_name" required />
              </label>
              <label>
                <span>Phone number</span>
                <input name="phone_number" />
              </label>
              <label>
                <span>External ID</span>
                <input name="external_id_number" />
              </label>
              <label>
                <span>Address</span>
                <input name="address" />
              </label>
              <label>
                <span>Notes</span>
                <textarea name="notes" rows={3} />
              </label>
              <button className="primary-button" disabled={isSaving} type="submit">
                <Plus aria-hidden="true" size={15} />
                {isSaving ? "Creating" : "Create borrower"}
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
