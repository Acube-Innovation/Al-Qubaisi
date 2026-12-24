### Al-Qubaisi Modifications

Modifications in Al-Qubaisi

### Installation

You can install this app using the [bench](https://github.com/frappe/bench) CLI:

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app $URL_OF_THIS_REPO --branch develop
bench install-app al_qubaisi_modifications
```

### LithosPOS ADSR v1 setup

The LithosPOS integration posts each outlet's trading day as one submitted **Branch Sales**. Its source is the LithosPOS [ADSR API v1](https://developer.lithospos.com/docs/products/adsr-api/overview/). The client is in `lithos_adsr.py` and the sync in `lithos.py`.

#### How it works

- The sync runs every night at **02:00 Asia/Dubai** (`hooks.py`). It pulls yesterday plus **Look-back Days** (default 7), so LithosPOS's late corrections are picked up. It needs System Settings → Time Zone set to `Asia/Dubai`.
- Each store pulls its range in windows of up to 31 days.
  - Each window costs one `reports/daily-sales` request. A day missing from it had no trading and is recorded as **No sales**.
  - Each day that traded costs two more requests, `reports/items` and `reports/sales` (more pages above 100 bills).
- **Reconciliation:** the day's item net (excluding VAT) must equal the total `taxableAmount` of its bills, within **Reconciliation Tolerance** (default 0.05). If it doesn't, the day is **Held** and nothing posts.
  - The daily-sales totals are stored on the Lithos Sync Log for information only. They are not the check, because LithosPOS's daily-sales double-counts discounts and includes tips and charges. `tests/fixtures/lithos_adsr/README.md` has the evidence.
- **Refunds** are recorded (`adsr_refund`) but not posted. **Voided bills** never appear in the API's figures.
- **Holding on unmapped items** works as before, and so does re-posting held days from the Sync Console. Days held under the legacy openApi feed re-post without reconciliation.

#### Getting access (LithosPOS developer console)

1. Create an **ADSR API** app. The API type can't be changed later.
2. **Sandbox:** create a sandbox merchant under *Sandbox*, then a key on the app's **API keys** tab with Environment = Sandbox.
   - The key starts `lp_ak_sb_`.
   - An `lp_sk_…` value is the app's client secret, not a key; the API answers it with 401 `partner.token_missing`.
3. **Production:** this takes three steps.
   1. **App review:** submit on the app's *Review* tab, with a walkthrough video against sandbox, and wait for APPROVED.
   2. **Access request:** on the *Access* tab, file one with Al-Qubaisi's numeric **company id**.
   3. **Merchant approval:** Al-Qubaisi's account owner approves it under *Settings → Connected apps* in their LithosPOS back office.

   Then create a key with Environment = Production. It starts `lp_ak_pk_`.
4. A key is shown **once**. Keep it in the password manager and never in code, chat or tickets. Keys don't expire. An app can have 5 active keys per environment.

#### Configuration

**LithosPOS Settings**

| Field | Value |
|---|---|
| Base URL | `https://api.lithospos.com/v1` |
| ADSR API Key | `lp_ak_pk_…` or `lp_ak_sb_…`. Key Environment is filled in from the prefix. |
| Company ID | The merchant's numeric LithosPOS company id. Required while Enabled is on. |
| Requests per Minute | 240. LithosPOS allows 300 a minute per app, across all stores and workers. |
| Reconciliation Tolerance | 0.05 |
| Look-back Days | 7 |

**Lithos Store**
- **Store ID** is the LithosPOS `storeId`, as listed by `GET /v1/stores` (the `id` field).
- **LithosPOS Company ID** is optional. It overrides the Settings value for that store.

**Test Connection** on LithosPOS Settings checks a store's previous day without posting anything. It shows:
- the key's environment
- whether the store is in the key's access
- the item lines, bills and variance
- the daily-sales figures

#### Going live

1. Note the current settings and the last 30 days of Lithos Sync Log statuses as a baseline. Save the legacy key and key id somewhere safe for rollback.
2. Deploy the app:
   ```bash
   bench --site <site> migrate
   bench build --app al_qubaisi_modifications
   ```
   The `migrate_lithos_to_adsr_v1` patch moves the Base URL, clears the legacy key and key id, and **disables** the integration.
3. Enter the production key and Company ID, plus any per-store overrides.
4. Run **Test Connection** for every enabled store. Each must show *access granted*.
5. **Parallel check:** run a Backfill of the last 30 days on 2–3 stores. Days already posted are only re-checked, never posted twice. Expect 0 *Changed* days and small variances, and look into every exception before go-live.
6. Tick **Enabled**. Watch the first two 02:00 runs in the Lithos Sync Console.

#### Errors

| What you see | What to do |
|---|---|
| `partner.api_key_invalid` | Create a new key and enter it. |
| `partner.token_missing` | Enter a key; the field may hold a client secret. |
| `partner.company_not_granted`, `partner.grant_missing` | The merchant hasn't approved the app, or withdrew approval. |
| `gateway.company_unknown` | Correct the Company ID in Settings or on the store. |
| `partner.env_mismatch` | A sandbox key is being used with a live company, or the reverse. |
| `partner.data_date_not_granted` | Set the store's Sync From Date on or after the date in the message. |
| `partner.rate_limited` | Retried automatically. If it keeps happening, lower Requests per Minute. |

How errors are handled:
- **Temporary errors** (429, 5xx, timeouts) are retried with backoff. A day that still fails is retried hourly, after 1, 2 and then 4 hours.
- **Permanent errors** use up the day's retries at once. A store-wide error, such as a bad key, a withdrawn approval or a wrong company id, also stops that store's job. The run's alert email names the error and the fix. The store stays enabled: once the cause is fixed, the next nightly run, or a Backfill, picks the days up again.

#### Rotating the key

1. Create a new key in the console.
2. Enter it in Settings and run Test Connection.
3. Revoke the old key. Revocation reaches live traffic within 5 minutes.

#### Rollback

1. Untick **Enabled**.
2. Check out the previous release and run `bench --site <site> migrate`.
3. Re-enter the legacy key and key id.

#### Tests

```bash
bench --site <site> set-config allow_tests true
bench --site <site> run-tests --app al_qubaisi_modifications --module al_qubaisi_modifications.tests.test_lithos_adsr
```

HTTP is mocked; no test calls LithosPOS. The fixtures in `tests/fixtures/lithos_adsr/` are real sandbox responses, sanitised.

### Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/al_qubaisi_modifications
pre-commit install
```

Pre-commit is configured to use the following tools for checking and formatting your code:

- ruff
- eslint
- prettier
- pyupgrade

### CI

This app can use GitHub Actions for CI. The following workflows are configured:

- CI: Installs this app and runs unit tests on every push to `develop` branch.
- Linters: Runs [Frappe Semgrep Rules](https://github.com/frappe/semgrep-rules) and [pip-audit](https://pypi.org/project/pip-audit/) on every pull request.


### License

mit

### Store returns to the factory

A store returns goods on a received purchase order in LithosPOS (Inventory > Purchase Orders > the order > Return). The 15-minute store order pull reads it with the same Full API app, through `GET /purchase-orders?transactions=true`. The API is read-only for returns: a return made in ERPNext does not reach LithosPOS.

1. Each return becomes a **Lithos Store Return**, with a draft return Delivery Note in the factory and a draft debit note in the outlet company.
2. The factory counts the goods, corrects the return Delivery Note and submits it.
3. The factory's credit note and the store's debit note are submitted with the counted quantities.

LithosPOS sends a return's number, date and totals, but not its items. Such a return is **Held**: a Lithos Manager opens it, picks the **Store Order**, enters the items and quantities (in the stock UOM), saves and presses **Try Again**. That makes the drafts of step 1. The pull does not change what was entered.

A return that LithosPOS does send items for is drafted by itself. One that cannot be matched is **Held** with the reason, and tried again on every pull.

To switch it on: make one return in LithosPOS, press **Store Orders > Test Store Orders** on LithosPOS Settings, and check that it counts the return. Then set **Pull Returns Dated From**. LithosPOS does not document the fields of a return, so check the first one against LithosPOS before relying on it.
