import type { Payment, PaymentAllocationType } from "./types";

// Keep monetary aggregation in integer cents; only chart proportions use Number.
export function moneyToCents(value: string): bigint {
  const match = /^(-?)(\d+)(?:\.(\d{1,2}))?$/.exec(value);
  if (!match) throw new Error(`Invalid monetary value: ${value}`);
  const cents =
    BigInt(match[2]) * BigInt(100) + BigInt((match[3] ?? "").padEnd(2, "0"));
  return match[1] ? -cents : cents;
}

export function centsToMoney(cents: bigint): string {
  const absolute = cents < BigInt(0) ? -cents : cents;
  return `${cents < BigInt(0) ? "-" : ""}${absolute / BigInt(100)}.${String(absolute % BigInt(100)).padStart(2, "0")}`;
}

export function proportion(value: bigint, total: bigint): number {
  return total > BigInt(0) ? Number((value * BigInt(10000)) / total) / 100 : 0;
}

export function buildPaymentCharts(payments: Payment[], asOfDate: string) {
  const end = new Date(`${asOfDate}T00:00:00Z`);
  const days = Array.from({ length: 7 }, (_, index) => {
    const day = new Date(end);
    day.setUTCDate(end.getUTCDate() - 6 + index);
    return {
      date: day.toISOString().slice(0, 10),
      label: new Intl.DateTimeFormat("en-US", {
        weekday: "short",
        timeZone: "UTC"
      }).format(day),
      total: BigInt(0),
      count: 0
    };
  });
  const byDate = new Map(days.map((day) => [day.date, day]));
  const methods = new Map<string, bigint>();
  const allocationLabels: Record<PaymentAllocationType, string> = {
    regular_principal: "Loan principal",
    regular_interest: "Regular interest",
    late_charge_principal: "Late-charge principal",
    late_charge_interest: "Late-charge interest"
  };
  const allocationTotals = new Map<PaymentAllocationType, bigint>(
    (Object.keys(allocationLabels) as PaymentAllocationType[]).map((key) => [
      key,
      BigInt(0)
    ])
  );
  let count = 0;
  let total = BigInt(0);
  for (const payment of payments) {
    const day = byDate.get(payment.payment_date);
    if (!day || payment.status !== "recorded") continue;
    const amount = moneyToCents(payment.amount);
    day.total += amount;
    day.count += 1;
    total += amount;
    count += 1;
    const method = payment.payment_method?.trim().toLowerCase() || "Not specified";
    methods.set(method, (methods.get(method) ?? BigInt(0)) + amount);
    for (const allocation of payment.allocations) {
      allocationTotals.set(
        allocation.allocation_type,
        (allocationTotals.get(allocation.allocation_type) ?? BigInt(0)) +
          moneyToCents(allocation.amount)
      );
    }
  }
  const methodRows = Array.from(methods, ([label, value]) => ({ label, value })).sort(
    (a, b) =>
      a.value === b.value ? a.label.localeCompare(b.label) : a.value > b.value ? -1 : 1
  );
  // Preserve the total when the chart has more methods than it can show individually.
  const visibleMethods =
    methodRows.length > 5
      ? [
          ...methodRows.slice(0, 4),
          {
            label: "Other methods",
            value: methodRows.slice(4).reduce((sum, row) => sum + row.value, BigInt(0))
          }
        ]
      : methodRows;
  return {
    days,
    count,
    total,
    methods: visibleMethods,
    allocations: Array.from(allocationTotals, ([key, value]) => ({
      label: allocationLabels[key],
      value
    }))
  };
}
