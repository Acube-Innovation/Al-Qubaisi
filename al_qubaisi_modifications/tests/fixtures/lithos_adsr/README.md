# LithosPOS ADSR v1 fixtures (Phase 0 evidence)

Real responses from the LithosPOS sandbox (merchant "Al-Qubaisi Test Restaurant",
store 1), captured on 1 December 2026 with a read-only probe. Sanitised: the company id
is replaced with 1033, and customer, staff and card fields are removed from bills.
No key appears in these files.

| File | Request |
|---|---|
| `stores.json` | `GET /v1/stores?type=0&limit=100` |
| `daily_sales_window.json` | `GET /v1/reports/daily-sales` for 2026-11-01..2026-12-01 (31 days, inclusive) |
| `daily_sales_<day>.json`, `items_<day>.json`, `sales_<day>.json` | One store-day each: daily-sales, items report (`limit=100`), bill-level sales report (`limit=100`) |
| `daily_sales_empty_day.json`, `items_empty_day.json` | 2026-11-24, a day without trading |
| `error_window_too_large.json` | 61-day window: HTTP 400 `partner.window_too_large` |

## Findings that shaped the design

- **Items report rows** use the legacy names `Item`, `Barcode`, `Qty`, plus `Sales`
  (net, tax-exclusive, before bill discount) and `TAX` (= `VAT`). Numbers come as strings.
  `NetAmount` = `Sales` + `TAX`. Stable ids: `ItemId`, `SKU`. No store id on the row, only `Store` (name).
- **Days without trading are omitted** from daily-sales (`data: []`, `meta.days: 0`), not
  returned as zero rows as the vendor docs say. A missing day means "no sales", not an error.
- **daily-sales does not follow its documented formula** on days with discounts:
  `discountAmount` is twice the bill discount, and `netSales` does not deduct the discount
  (2026-11-30: bills received 90.47, `netSales` 91.47; 2026-12-01: `netSales` 80.30 =
  85.03 pre-discount sales - 4.73 refund). It also includes tips and service charges, which are
  on no item line.
- **Reconciliation basis (approved 1 Dec 2026, option 1):** the sum of item `Sales` must equal
  the sum of bill `taxableAmount` from `/v1/reports/sales` for the store-day. Exact on every
  sampled day: 37.48 (25 Nov), 80.45 (30 Nov), 80.98 (1 Dec). daily-sales figures are stored
  for information only.
- **Errors** use `{status, statusCode, timestamp, path, message, code, params, correlationId}`.
  Responses carry `X-RateLimit-Limit` / `-Remaining` / `-Reset` headers.
