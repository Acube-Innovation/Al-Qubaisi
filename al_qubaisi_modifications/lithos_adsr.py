# Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
# For license information, please see license.txt

"""LithosPOS ADSR API v1 client and adapter.

Docs: https://developer.lithospos.com/docs/products/adsr-api/overview/
Evidence: Phase 0 sandbox responses of 1 Dec 2026, kept (sanitised) in
tests/fixtures/lithos_adsr/ with a README.

What the live API does, where it differs from or goes beyond the vendor docs:

* Every request needs ``X-API-Key`` plus ``companyId``; a key alone names no merchant.
  An ``lp_sk_`` client secret in that header is not a key (401 ``partner.token_missing``).
* ``/reports/items`` rows keep the legacy names ``Item``, ``Barcode``, ``Qty`` and add
  ``Sales`` (net, tax exclusive, before the bill discount) and ``TAX``. Numbers are strings.
  Rows carry the store's name but not its id.
* ``/reports/daily-sales`` **omits** days without trading (``data: []``) instead of
  returning zero rows, and reports the store ids it covered in ``meta.storeIds``.
* daily-sales does not follow its own definitions on discount days: ``discountAmount``
  is twice the bill discount and ``netSales`` does not deduct it, and it includes tips and
  service charges that are on no item line. It cannot be the control total.
* Reconciliation therefore uses the bill-level ``/reports/sales`` report (RECON_BASIS
  "bills", approved 1 Dec 2026): the item ``Sales`` of a store-day must equal the sum of its
  bills' ``taxableAmount``. Sandbox store 1: 37.48 = 37.48 (25 Nov), 80.45 = 80.45
  (30 Nov, with charges, a tip and a discount), 80.98 = 80.98 (1 Dec, with a discount and a
  refund). Bill rows hold customer names, phones and e-mails, so only totals are kept.
* A 31-day window counted inclusively is accepted; 32+ days is 400 ``partner.window_too_large``.
* Errors look like ``{status, statusCode, timestamp, path, message, code, params,
  correlationId}``; responses carry ``X-RateLimit-*`` headers. The app budget is 300 a minute.
"""

import time

import frappe
import requests
from frappe import _
from frappe.utils import add_days, cint, date_diff, flt, getdate

API_SOURCE = "adsr-v1"
SALE = "Sale"  # Type of the normalised group, as in the legacy feed
RECON_BASIS = "bills"  # item Sales vs bill taxableAmount, see the module docstring

MAX_WINDOW_DAYS = 31  # inclusive; one more and the API answers partner.window_too_large
PAGE_LIMIT = 100  # the API maximum for paged reports
MAX_PAGES = 50  # 5,000 rows for one store-day; more means the paging is not advancing
REQUEST_TIMEOUT = (10, 60)  # (connect, read): a hung socket must not wedge the worker

# Retries for transient failures: 1 try + 3 retries, waiting 2, 4, 8 s. Retry-After wins.
MAX_ATTEMPTS = 4
BACKOFF_SECONDS = (2, 4, 8)
MAX_RETRY_AFTER = 60
TRANSIENT_STATUS = {429, 500, 502, 503, 504}

DEFAULT_REQUESTS_PER_MINUTE = 240
MAX_REQUESTS_PER_MINUTE = 300
THROTTLE_KEY = "lithos_adsr_rpm"

# Codes that will fail the same way however often they are retried. Any other 4xx except
# 429 is permanent too; these are listed so the message can name the fix.
PERMANENT_CODES = {
	"partner.api_key_invalid",
	"partner.token_missing",
	"partner.company_param_required",
	"gateway.company_required",
	"gateway.company_unknown",
	"partner.company_not_granted",
	"partner.grant_missing",
	"partner.api_key_product",
	"partner.scope_denied",
	"partner.env_mismatch",
	"partner.ip_denied",
	"partner.data_date_not_granted",
}

# Errors that stop a whole store's job: no request for that store can succeed until
# someone acts in the LithosPOS console or in Settings.
STORE_FATAL_CODES = PERMANENT_CODES - {"partner.data_date_not_granted"}

# What a person has to do about a store-fatal error (translated when shown).
FIXES = {
	"partner.api_key_invalid": "Create a new ADSR API key and enter it in LithosPOS Settings.",
	"partner.token_missing": "Enter an ADSR API key (lp_ak_...) in LithosPOS Settings.",
	"partner.api_key_product": "The key is not from an ADSR app. Create one under the ADSR app.",
	"partner.env_mismatch": "Sandbox and production are mixed up: check the key against the Company ID.",
	"partner.company_not_granted": "The merchant has not approved the app, or withdrew approval.",
	"partner.grant_missing": "The merchant's approval was revoked. Ask them to approve the app again.",
	"gateway.company_unknown": "No LithosPOS merchant has this Company ID. Correct it in Settings, or on the store if it overrides it.",
	"partner.company_param_required": "Enter the Company ID in LithosPOS Settings.",
	"gateway.company_required": "Enter the Company ID in LithosPOS Settings.",
	"partner.scope_denied": "The key may not read this report. Check the app's API product.",
	"partner.ip_denied": "This server's IP address is not on the app's allowlist.",
}


class LithosAPIError(Exception):
	"""A failed LithosPOS request. ``permanent`` errors must not be retried."""

	def __init__(self, status, code, message, params=None, correlation_id=None):
		self.status = status
		self.code = code
		self.params = params or {}
		self.correlation_id = correlation_id
		self.permanent = code in PERMANENT_CODES or bool(status and 400 <= status < 500 and status != 429)
		text = f"LithosPOS {status or ''} {code or ''}: {message}"
		if correlation_id:
			text += f" (correlationId {correlation_id})"
		super().__init__(" ".join(text.split()))

	@property
	def store_fatal(self):
		return self.code in STORE_FATAL_CODES

	@property
	def fix(self):
		fix = FIXES.get(self.code)
		return _(fix) if fix else None


class ADSRClient:
	"""One LithosPOS merchant (company) through one ADSR key.

	Create one per store job. Every request is throttled by a per-minute counter in Redis
	that all workers share, so parallel store jobs stay inside the app's budget together.
	"""

	def __init__(self, settings, company_id):
		self.base = (settings.base_url or "").strip().rstrip("/")
		self.key = settings.get_password("api_key", raise_exception=False)
		self.company_id = str(company_id or "").strip()
		self.rpm = max(
			1, min(cint(settings.requests_per_minute) or DEFAULT_REQUESTS_PER_MINUTE, MAX_REQUESTS_PER_MINUTE)
		)
		if not (self.base and self.key and self.company_id):
			frappe.throw(_("LithosPOS Settings needs the Base URL, an ADSR API Key and a Company ID."))
		self.session = requests.Session()
		self.session.headers.update({"X-API-Key": self.key, "Accept": "application/json"})

	def __repr__(self):
		# Never let the key reach a traceback or a log line through repr().
		return f"<ADSRClient company={self.company_id} key={mask_key(self.key)}>"

	# -- transport -------------------------------------------------------------

	def get(self, path, **params):
		"""GET ``{base}/{path}`` with companyId added; return the parsed JSON body.

		Transient failures (429, 5xx, timeouts, dropped connections) are retried with backoff;
		anything else raises LithosAPIError at once.
		"""
		params = {k: v for k, v in params.items() if v is not None}
		params["companyId"] = self.company_id
		url = f"{self.base}/{path.lstrip('/')}"
		logger = frappe.logger("lithos")

		for attempt in range(1, MAX_ATTEMPTS + 1):
			throttle(self.rpm)
			wait = None
			try:
				response = self.session.get(url, params=params, timeout=REQUEST_TIMEOUT)
			except (requests.Timeout, requests.ConnectionError) as e:
				error = LithosAPIError(None, "network", type(e).__name__)
			else:
				logger.debug(f"LithosPOS GET {path} {safe_params(params)} -> {response.status_code}")
				body = read_body(response)
				if response.status_code == 200:
					if not isinstance(body, dict) or not isinstance(body.get("data"), list):
						raise LithosAPIError(200, "unexpected_shape", _("The response has no data list."))
					return body
				error = error_from(response.status_code, body)
				if response.status_code not in TRANSIENT_STATUS:
					raise error
				wait = retry_after(response)

			if attempt == MAX_ATTEMPTS:
				error.permanent = False
				raise error
			wait = wait if wait is not None else BACKOFF_SECONDS[attempt - 1]
			logger.warning(f"LithosPOS GET {path} attempt {attempt} failed ({error}); retrying in {wait}s")
			time.sleep(wait)

	def paged(self, path, **params):
		"""All rows of a paged report, following meta.total."""
		rows = []
		for page in range(1, MAX_PAGES + 1):
			body = self.get(path, page=page, limit=PAGE_LIMIT, **params)
			batch = body["data"]
			rows.extend(batch)
			total = cint((body.get("meta") or {}).get("total"))
			if len(batch) < PAGE_LIMIT or (total and len(rows) >= total):
				return rows
		raise LithosAPIError(
			None, "too_many_pages", _("{0} did not finish within {1} pages.").format(path, MAX_PAGES)
		)

	# -- reports ---------------------------------------------------------------

	def daily_sales(self, store_id, from_date, to_date):
		"""{date: row} for one store over at most 31 days. A day without trading has no row."""
		from_date, to_date = check_window(from_date, to_date)
		store_id = str(store_id)
		body = self.get(
			"reports/daily-sales", storeId=store_id, **{"from": str(from_date), "to": str(to_date)}
		)
		covered = [str(s) for s in (body.get("meta") or {}).get("storeIds") or []]
		if covered and covered != [store_id]:
			raise LithosAPIError(
				200, "store_mismatch", _("Asked for store {0}, got {1}.").format(store_id, ", ".join(covered))
			)
		rows = {}
		for row in body["data"]:
			day = getdate(row.get("date"))
			if not (from_date <= day <= to_date):
				raise LithosAPIError(
					200, "unexpected_shape", _("Row dated {0} is outside the window.").format(day)
				)
			rows[day] = row
		return rows

	def items(self, store_id, day):
		"""Every items-report row for one store-day."""
		day = str(getdate(day))
		return self.paged("reports/items", storeId=str(store_id), **{"from": day, "to": day})

	def bills(self, store_id, day):
		"""Every bill of one store-day from the sales report. Holds personal data: summarise, don't store."""
		day = str(getdate(day))
		return self.paged("reports/sales", storeId=str(store_id), **{"from": day, "to": day})

	def stores(self):
		"""Every store (type 0, not warehouses) the key can see for the company."""
		return self.paged("stores", type=0)


# -- adapter -------------------------------------------------------------------


def to_group(day, rows):
	"""Items-report rows -> the normalised group that build_rows, re-post and the Workbench read.

	Same keys as a legacy Sale group (Items[].Item/Barcode/Qty/Net/Tax), so held days from
	either feed re-post the same way. Raw keeps the rows as received, as evidence on the log.
	"""
	items = []
	for row in rows:
		items.append(
			{
				"Item": row.get("Item"),
				"Barcode": str(row.get("Barcode") or "").strip(),
				"Qty": flt(row.get("Qty")),
				"Net": flt(row.get("Sales")),
				"Tax": flt(row.get("TAX") if row.get("TAX") is not None else row.get("VAT")),
				"ItemId": row.get("ItemId"),
				"SKU": row.get("SKU"),
			}
		)
	return {"Date": str(getdate(day)), "Type": SALE, "Source": API_SOURCE, "Items": items, "Raw": rows}


def bill_totals(bills):
	"""Totals of one store-day's bills. Only these are kept, never the bills themselves.

	Voided bills are left out because the items report excludes them. The sandbox had none,
	so ``voided`` is recorded to make the assumption visible if live data disagrees.
	"""
	totals = frappe._dict(
		bills=0, voided=0, taxable=0.0, tax=0.0, discount=0.0, charges=0.0, tips=0.0, received=0.0
	)
	for bill in bills:
		if bill.get("avoid") or bill.get("VoidDate"):
			totals.voided += 1
			continue
		totals.bills += 1
		totals.taxable += flt(bill.get("taxableAmount"))
		totals.tax += flt(bill.get("taxAmount1")) + flt(bill.get("taxAmount2")) + flt(bill.get("cessAmount"))
		totals.discount += flt(bill.get("DiscountAmount"))
		totals.charges += flt(bill.get("chargeAmount"))
		totals.tips += flt(bill.get("TipAmount"))
		totals.received += flt(bill.get("recivedAmount"))  # sic: the API's spelling
	for key in ("taxable", "tax", "discount", "charges", "tips", "received"):
		totals[key] = flt(totals[key], 2)
	return totals


def expected_item_net(totals):
	"""What the day's item net must come to, per RECON_BASIS: the bills' taxable total."""
	return flt((totals or {}).get("taxable"), 2)


def reconcile(lithos_net, totals, tolerance):
	"""(expected, variance, ok) for a store-day. Compared at 2 decimals, as the POS rounds."""
	expected = expected_item_net(totals)
	variance = flt(flt(lithos_net, 2) - expected, 2)
	return expected, variance, abs(variance) <= flt(tolerance, 2)


def is_zero_day(row):
	"""True when daily-sales shows no trading. A missing row is how the API says so."""
	return not row or (
		not flt(row.get("grossSales"))
		and not cint(row.get("transactionCount"))
		and not flt(row.get("refundAmount"))
	)


# -- helpers -------------------------------------------------------------------


def check_window(from_date, to_date):
	"""Dates of a valid window, or raise before any request is made: a bad window is a bug."""
	from_date, to_date = getdate(from_date), getdate(to_date)
	if to_date < from_date:
		raise ValueError(f"LithosPOS window ends before it starts: {from_date} to {to_date}")
	if date_diff(to_date, from_date) + 1 > MAX_WINDOW_DAYS:
		raise ValueError(f"LithosPOS window {from_date} to {to_date} is longer than {MAX_WINDOW_DAYS} days")
	return from_date, to_date


def windows(from_date, to_date):
	"""Split an inclusive range into consecutive windows of at most 31 days."""
	start, end = getdate(from_date), getdate(to_date)
	while start <= end:
		stop = min(getdate(add_days(start, MAX_WINDOW_DAYS - 1)), end)
		yield start, stop
		start = getdate(add_days(stop, 1))


def throttle(rpm):
	"""Wait until this minute's shared request count is under ``rpm``, then count this request."""
	cache = frappe.cache()
	while True:
		minute = int(time.time() // 60)
		key = cache.make_key(f"{THROTTLE_KEY}:{minute}")
		count = cache.incr(key)
		if count == 1:
			cache.expire(key, 70)
		if count <= rpm:
			return
		time.sleep(max(0.1, (minute + 1) * 60 - time.time()))


def read_body(response):
	try:
		return response.json()
	except ValueError:
		return {"message": (response.text or "")[:500]}


def error_from(status, body):
	"""LithosAPIError from an error response. The envelope is parsed defensively."""
	body = body if isinstance(body, dict) else {}
	nested = body.get("error") if isinstance(body.get("error"), dict) else {}
	code = (
		body.get("code")
		or nested.get("code")
		or (body.get("error") if isinstance(body.get("error"), str) else None)
	)
	message = body.get("message") or nested.get("message") or _("HTTP {0}").format(status)
	params = body.get("params") or nested.get("params") or {}
	return LithosAPIError(status, code, message, params, body.get("correlationId"))


def retry_after(response):
	value = response.headers.get("Retry-After")
	try:
		return min(max(float(value), 0), MAX_RETRY_AFTER) if value is not None else None
	except ValueError:
		return None


def safe_params(params):
	"""Request params for a log line. The key travels in a header, never in params."""
	return {k: v for k, v in params.items() if k.lower() not in ("key", "api_key", "apikey")}


def mask_key(key):
	"""lp_ak_sb_****1234: enough to tell keys apart, never enough to use one."""
	key = key or ""
	if len(key) < 13:
		return "****"
	return f"{key[:9]}****{key[-4:]}"
