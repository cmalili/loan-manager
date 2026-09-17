const { test } = require("node:test");
const assert = require("node:assert/strict");
const {
  buildPaymentCharts,
  moneyToCents,
  centsToMoney,
  proportion
} = require("../src/lib/dashboard.ts");

const payment = (overrides = {}) => ({
  amount: "0.10",
  payment_date: "2026-09-17",
  payment_method: "Cash",
  status: "recorded",
  allocations: [],
  ...overrides
});

test("decimal conversion preserves cents and rejects silent precision loss", () => {
  for (const value of ["0.00", "0.01", "-0.01", "-12.34", "9999999999.99"]) {
    assert.equal(centsToMoney(moneyToCents(value)), value);
  }
  assert.equal(moneyToCents("12.3"), 1230n);
  assert.equal(moneyToCents("12"), 1200n);
  assert.throws(() => moneyToCents("1.001"));
  assert.throws(() => moneyToCents("NaN"));
  assert.equal(proportion(0n, 0n), 0);
});

test("weekly charts include both boundaries, exclude future and reversed payments, and sum exactly", () => {
  const result = buildPaymentCharts(
    [
      payment({ payment_date: "2026-09-11" }),
      payment({ amount: "0.20", payment_method: " cash " }),
      payment({ amount: "100.00", payment_date: "2026-09-10" }),
      payment({ amount: "200.00", payment_date: "2026-09-18" }),
      payment({ amount: "300.00", status: "reversed" })
    ],
    "2026-09-17"
  );
  assert.equal(result.total, 30n);
  assert.equal(result.count, 2);
  assert.equal(result.days.length, 7);
  assert.equal(result.days[0].date, "2026-09-11");
  assert.equal(result.days[6].date, "2026-09-17");
  assert.equal(result.days[0].total, 10n);
  assert.equal(result.days[6].total, 20n);
  assert.equal(result.days[1].count, 0);
  assert.deepEqual(result.methods, [{ label: "cash", value: 30n }]);
});

test("method grouping retains all amounts and treats blank methods consistently", () => {
  const result = buildPaymentCharts(
    [
      ...["cash", "bank", "card", "cheque", "transfer", "other"].map((method) =>
        payment({ amount: "1.00", payment_method: method })
      ),
      payment({ payment_method: null }),
      payment({ payment_method: " " })
    ],
    "2026-09-17"
  );
  assert.equal(result.methods.length, 5);
  assert.equal(result.methods.at(-1).label, "Other methods");
  assert.equal(
    result.methods.reduce((total, row) => total + row.value, 0n),
    result.total
  );
});

test("allocation chart separates original debt and late charges", () => {
  const result = buildPaymentCharts(
    [
      payment({
        amount: "10.00",
        allocations: [
          { allocation_type: "late_charge_interest", amount: "1.00" },
          { allocation_type: "late_charge_principal", amount: "2.00" },
          { allocation_type: "regular_interest", amount: "3.00" },
          { allocation_type: "regular_principal", amount: "4.00" }
        ]
      })
    ],
    "2026-09-17"
  );
  assert.deepEqual(
    result.allocations.map((row) => row.value),
    [400n, 300n, 200n, 100n]
  );
  assert.equal(
    result.allocations.reduce((total, row) => total + row.value, 0n),
    result.total
  );
});

test("empty and year-boundary periods retain all seven days", () => {
  const result = buildPaymentCharts([], "2026-01-02");
  assert.equal(result.days[0].date, "2025-12-27");
  assert.equal(result.days[6].date, "2026-01-02");
  assert.equal(result.count, 0);
  assert.equal(result.total, 0n);
  assert.deepEqual(result.methods, []);
});
