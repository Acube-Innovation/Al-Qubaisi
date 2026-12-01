# Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
# For license information, please see license.txt

"""Unit tests for the LithosPOS ADSR v1 client and adapter.

HTTP is mocked throughout; fixtures are sanitised sandbox responses (see fixtures/lithos_adsr/README.md).
No test calls the real API.
"""

import json
import os
from unittest.mock import patch

import frappe
import requests
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, date_diff, getdate

from al_qubaisi_modifications import lithos_adsr
from al_qubaisi_modifications.lithos import MAPPED, Line, build_rows, item_totals
from al_qubaisi_modifications.lithos_adsr import (
	ADSRClient,
	LithosAPIError,
	bill_totals,
	check_window,
	is_zero_day,
	mask_key,
	reconcile,
	to_group,
	windows,
)

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "lithos_adsr")
KEY = "lp_ak_sb_" + "k" * 36 + "9876"
DAYS = {"2026-11-25": "20261125", "2026-11-30": "20261130", "2026-12-01": "20261201"}


def fixture(name):
	with open(os.path.join(FIXTURES, name)) as f:
		return json.load(f)


class FakeResponse:
	def __init__(self, status_code=200, body=None, headers=None):
		self.status_code = status_code
		self._body = body if body is not None else {"data": []}
		self.headers = headers or {}
		self.text = json.dumps(self._body)

	def json(self):
		return self._body


class FakeSettings(frappe._dict):
	def get_password(self, fieldname, raise_exception=True):
		return self.get("_" + fieldname)


def settings(**overrides):
	values = {"base_url": "https://api.lithospos.com/v1", "_api_key": KEY, "requests_per_minute": 240}
	values.update(overrides)
	return FakeSettings(values)


def page(rows, total, page_no=1):
	return FakeResponse(body={"data": rows, "meta": {"page": page_no, "limit": 100, "total": total}})


class StubResolver:
	"""Maps every line, every item has a BOM: isolates build_rows from item master data."""

	def resolve(self, barcode, pos_name):
		return Line("ITEM-" + (barcode or pos_name), MAPPED)

	def has_bom(self, item_code):
		return True


@patch.object(lithos_adsr, "throttle", lambda rpm: None)
@patch.object(lithos_adsr.time, "sleep")
class TestADSRClient(FrappeTestCase):
	def client(self, **overrides):
		return ADSRClient(settings(**overrides), "1033")

	def test_headers_and_company_id(self, sleep):
		with patch.object(requests.Session, "get", autospec=True, return_value=page([], 0)) as get:
			self.client().stores()
		session, url = get.call_args.args
		self.assertEqual(url, "https://api.lithospos.com/v1/stores")
		self.assertEqual(session.headers["X-API-Key"], KEY)
		params = get.call_args.kwargs["params"]
		self.assertEqual(params["companyId"], "1033")
		self.assertEqual(params["type"], 0)
		self.assertNotIn(KEY, json.dumps(params))

	def test_key_never_in_errors_or_repr(self, sleep):
		body = {
			"status": "error",
			"statusCode": 401,
			"message": "Unknown key",
			"code": "partner.api_key_invalid",
		}
		client = self.client()
		with patch.object(requests.Session, "get", return_value=FakeResponse(401, body)):
			with self.assertRaises(LithosAPIError) as raised:
				client.stores()
		self.assertNotIn(KEY, str(raised.exception))
		self.assertNotIn(KEY, repr(client))
		self.assertIn("lp_ak_sb_****9876", repr(client))

	def test_needs_key_and_company(self, sleep):
		with self.assertRaises(frappe.ValidationError):
			ADSRClient(settings(_api_key=None), "1033")
		with self.assertRaises(frappe.ValidationError):
			ADSRClient(settings(), "")

	def test_daily_sales_window_guard(self, sleep):
		with patch.object(requests.Session, "get") as get:
			with self.assertRaises(ValueError):
				self.client().daily_sales(1, "2026-11-01", "2026-12-02")  # 32 days
			with self.assertRaises(ValueError):
				self.client().daily_sales(1, "2026-11-02", "2026-11-01")
		get.assert_not_called()
		self.assertEqual(check_window("2026-11-01", "2026-12-01")[1], getdate("2026-12-01"))  # 31 accepted

	def test_windows_split(self, sleep):
		start, end = getdate("2026-01-01"), getdate(add_days("2026-01-01", 299))  # 300 days
		parts = list(windows(start, end))
		self.assertEqual(len(parts), 10)
		self.assertEqual(parts[0][0], start)
		self.assertEqual(parts[-1][1], end)
		for (a, b), nxt in zip(parts, [*parts[1:], None], strict=True):
			self.assertLessEqual(date_diff(b, a) + 1, 31)
			if nxt:
				self.assertEqual(date_diff(nxt[0], b), 1)

	def test_daily_sales_rows_and_empty_day(self, sleep):
		client = self.client()
		with patch.object(
			requests.Session, "get", return_value=FakeResponse(body=fixture("daily_sales_window.json"))
		):
			rows = client.daily_sales(1, "2026-11-01", "2026-12-01")
		self.assertEqual(len(rows), 7)
		self.assertEqual(rows[getdate("2026-11-30")]["grossSales"], 93.47)
		self.assertNotIn(getdate("2026-11-24"), rows)  # no trading -> no row
		self.assertTrue(is_zero_day(rows.get(getdate("2026-11-24"))))
		self.assertFalse(is_zero_day(rows[getdate("2026-11-30")]))

		with patch.object(
			requests.Session, "get", return_value=FakeResponse(body=fixture("daily_sales_empty_day.json"))
		):
			self.assertEqual(client.daily_sales(1, "2026-11-24", "2026-11-24"), {})

	def test_daily_sales_store_mismatch(self, sleep):
		body = fixture("daily_sales_20261130.json")
		with patch.object(requests.Session, "get", return_value=FakeResponse(body=body)):
			with self.assertRaises(LithosAPIError) as raised:
				self.client().daily_sales(2, "2026-11-30", "2026-11-30")
		self.assertEqual(raised.exception.code, "store_mismatch")

	def test_items_pagination(self, sleep):
		rows = [{"Item": f"I{i}"} for i in range(230)]
		pages = [page(rows[0:100], 230, 1), page(rows[100:200], 230, 2), page(rows[200:], 230, 3)]
		with patch.object(requests.Session, "get", side_effect=pages) as get:
			got = self.client().items(1, "2026-11-30")
		self.assertEqual(len(got), 230)
		self.assertEqual(get.call_count, 3)
		self.assertEqual([c.kwargs["params"]["page"] for c in get.call_args_list], [1, 2, 3])
		params = get.call_args.kwargs["params"]
		self.assertEqual((params["from"], params["to"], params["limit"]), ("2026-11-30", "2026-11-30", 100))

	def test_items_stops_on_short_page(self, sleep):
		# meta.total missing or wrong: a short page still ends the walk.
		short = FakeResponse(body={"data": [{"Item": "x"}] * 40, "meta": {}})
		with patch.object(
			requests.Session, "get", side_effect=[page([{"Item": "y"}] * 100, 0), short]
		) as get:
			self.assertEqual(len(self.client().items(1, "2026-11-30")), 140)
		self.assertEqual(get.call_count, 2)

	def test_items_page_guard(self, sleep):
		with patch.object(requests.Session, "get", return_value=page([{"Item": "y"}] * 100, 0)) as get:
			with self.assertRaises(LithosAPIError) as raised:
				self.client().items(1, "2026-11-30")
		self.assertEqual(raised.exception.code, "too_many_pages")
		self.assertEqual(get.call_count, lithos_adsr.MAX_PAGES)

	def test_unexpected_shape(self, sleep):
		with patch.object(requests.Session, "get", return_value=FakeResponse(body={"rows": []})):
			with self.assertRaises(LithosAPIError) as raised:
				self.client().stores()
		self.assertEqual(raised.exception.code, "unexpected_shape")

	def test_transient_retry_honours_retry_after(self, sleep):
		limited = FakeResponse(
			429, {"code": "partner.rate_limited", "message": "slow down"}, {"Retry-After": "3"}
		)
		with patch.object(requests.Session, "get", side_effect=[limited, page([], 0)]) as get:
			self.client().stores()
		self.assertEqual(get.call_count, 2)
		sleep.assert_called_once_with(3.0)

	def test_network_error_retried(self, sleep):
		with patch.object(requests.Session, "get", side_effect=[requests.Timeout(), page([], 0)]) as get:
			self.client().stores()
		self.assertEqual(get.call_count, 2)
		sleep.assert_called_once_with(2)

	def test_retries_exhausted(self, sleep):
		down = FakeResponse(503, {"code": "partner.api_key_unavailable", "message": "try later"})
		with patch.object(requests.Session, "get", return_value=down) as get:
			with self.assertRaises(LithosAPIError) as raised:
				self.client().stores()
		self.assertEqual(get.call_count, lithos_adsr.MAX_ATTEMPTS)
		self.assertEqual([c.args[0] for c in sleep.call_args_list], [2, 4, 8])
		self.assertFalse(raised.exception.permanent)

	def test_permanent_error_not_retried(self, sleep):
		body = {
			"status": "error",
			"statusCode": 403,
			"message": "Merchant has not approved this app.",
			"code": "partner.company_not_granted",
			"correlationId": "abc-123",
		}
		with patch.object(requests.Session, "get", return_value=FakeResponse(403, body)) as get:
			with self.assertRaises(LithosAPIError) as raised:
				self.client().stores()
		error = raised.exception
		self.assertEqual(get.call_count, 1)
		sleep.assert_not_called()
		self.assertTrue(error.permanent)
		self.assertTrue(error.store_fatal)
		self.assertTrue(error.fix)
		self.assertIn("abc-123", str(error))

	def test_error_envelope_from_fixture(self, sleep):
		recorded = fixture("error_window_too_large.json")
		with patch.object(
			requests.Session, "get", return_value=FakeResponse(recorded["status_code"], recorded["body"])
		):
			with self.assertRaises(LithosAPIError) as raised:
				self.client().get(
					"reports/daily-sales", storeId="2", **{"from": "2026-10-02", "to": "2026-12-01"}
				)
		error = raised.exception
		self.assertEqual((error.status, error.code), (400, "partner.window_too_large"))
		self.assertEqual(error.params, {"maxDays": 31})
		self.assertTrue(error.permanent)
		self.assertFalse(error.store_fatal)


class TestADSRAdapter(FrappeTestCase):
	def test_to_group_shape(self):
		rows = fixture("items_20261130.json")["data"]
		group = to_group("2026-11-30", rows)
		self.assertEqual((group["Date"], group["Type"], group["Source"]), ("2026-11-30", "Sale", "adsr-v1"))
		self.assertEqual(group["Raw"], rows)
		burger = next(i for i in group["Items"] if i["Item"] == "Classic Chicken Burger")
		self.assertEqual(
			{k: burger[k] for k in ("Barcode", "Qty", "Net", "Tax")},
			{"Barcode": "900000000001", "Qty": 5.0, "Net": 49.95, "Tax": 2.5},
		)

		lines, net, tax = item_totals(group)
		self.assertEqual((lines, round(net, 2), round(tax, 2)), (3, 80.45, 4.03))

		built = build_rows(group, StubResolver())
		self.assertEqual(len(built.rows), 3)
		self.assertAlmostEqual(built.expected, 80.45, places=6)
		row = next(r for r in built.rows if r["pos_item_name"] == "Classic Chicken Burger")
		self.assertAlmostEqual(row["rate"], 9.99, places=6)
		self.assertAlmostEqual(row["tax_rate"], 2.5 / 49.95 * 100, places=6)

	def test_reconciliation_basis_matches_fixtures(self):
		"""Item net equals the bills' taxable total on every sampled day; daily-sales would not."""
		for day, tag in DAYS.items():
			_, net, _ = item_totals(to_group(day, fixture(f"items_{tag}.json")["data"]))
			totals = bill_totals(fixture(f"sales_{tag}.json")["data"])
			expected, variance, ok = reconcile(net, totals, 0.05)
			self.assertTrue(ok, f"{day}: items {net} vs bills {expected}")
			self.assertEqual(variance, 0.0, day)

		# Why daily-sales is not the basis: on 30 Nov it is 7.00 away (charges, tip, discount).
		daily = fixture("daily_sales_20261130.json")["data"][0]
		self.assertEqual(round(daily["netSales"] - daily["taxAmount"] - 80.45, 2), 7.0)

	def test_bill_totals(self):
		totals = bill_totals(fixture("sales_20261130.json")["data"])
		self.assertEqual(
			{k: totals[k] for k in ("bills", "voided", "taxable", "discount", "charges", "tips", "received")},
			{
				"bills": 5,
				"voided": 0,
				"taxable": 80.45,
				"discount": 1.0,
				"charges": 5.0,
				"tips": 2.0,
				"received": 90.47,
			},
		)
		voided = [
			{"taxableAmount": "10", "avoid": True},
			{"taxableAmount": "5", "VoidDate": "2026-11-30 10:00:00"},
		]
		totals = bill_totals(fixture("sales_20261130.json")["data"] + voided)
		self.assertEqual((totals.bills, totals.voided, totals.taxable), (5, 2, 80.45))

	def test_hold_threshold(self):
		totals = {"taxable": 100.0}
		self.assertTrue(reconcile(100.05, totals, 0.05)[2])
		self.assertFalse(reconcile(100.06, totals, 0.05)[2])
		self.assertEqual(reconcile(99.94, totals, 0.05)[1], -0.06)

	def test_mask_key(self):
		self.assertEqual(mask_key(KEY), "lp_ak_sb_****9876")
		self.assertEqual(mask_key("short"), "****")
		self.assertEqual(mask_key(None), "****")


class TestThrottle(FrappeTestCase):
	def test_third_call_in_a_minute_waits(self):
		clock = {"now": 4_102_444_800.0}  # 2100-01-01: a minute no real request will share

		def sleep(seconds):
			clock["now"] += seconds

		cache = frappe.cache()
		with (
			patch.object(lithos_adsr.time, "time", lambda: clock["now"]),
			patch.object(lithos_adsr.time, "sleep", side_effect=sleep) as slept,
		):
			lithos_adsr.throttle(2)
			lithos_adsr.throttle(2)
			slept.assert_not_called()
			lithos_adsr.throttle(2)
			slept.assert_called_once_with(60.0)
		minute = int(4_102_444_800 // 60)
		for m in (minute, minute + 1):
			cache.delete(cache.make_key(f"{lithos_adsr.THROTTLE_KEY}:{m}"))


class TestSettingsValidation(FrappeTestCase):
	def attempt(self, **values):
		doc = frappe.get_single("LithosPOS Settings")
		doc.update({"enabled": 0, "company_id": "", "api_key": "", **values})
		try:
			doc.save(ignore_permissions=True)
			return doc.key_environment
		finally:
			frappe.db.rollback()

	def test_key_prefix_and_environment(self):
		self.assertEqual(self.attempt(api_key="lp_ak_sb_" + "x" * 40), "Sandbox")
		self.assertEqual(self.attempt(api_key="lp_ak_pk_" + "x" * 40), "Production")
		with self.assertRaises(frappe.ValidationError):
			self.attempt(api_key="lp_sk_sb_" + "x" * 32)

	def test_company_id_and_base_url(self):
		with self.assertRaises(frappe.ValidationError):
			self.attempt(company_id="abc")
		with self.assertRaises(frappe.ValidationError):
			self.attempt(enabled=1, api_key="lp_ak_sb_" + "x" * 40)
		with self.assertRaises(frappe.ValidationError):
			self.attempt(base_url="http://api.lithospos.com/v1")
		with self.assertRaises(frappe.ValidationError):
			self.attempt(requests_per_minute=301)


# -- Phase 3: the sync pipeline (lithos.py) on a throwaway store ---------------

TEST_STORE = "T-ADSR-TEST"
DAY = getdate("2099-01-05")  # far from any real trading day


class FakeClient:
	"""Stands in for ADSRClient: canned rows per day, optional errors, and a call log."""

	def __init__(self, daily=None, items=None, bills=None, daily_errors=None, items_errors=None):
		self.daily = {getdate(k): v for k, v in (daily or {}).items()}
		self.items_by_day = {getdate(k): v for k, v in (items or {}).items()}
		self.bills_by_day = {getdate(k): v for k, v in (bills or {}).items()}
		self.daily_errors = list(daily_errors or [])
		self.items_errors = {getdate(k): v for k, v in (items_errors or {}).items()}
		self.calls = []

	def daily_sales(self, store_id, from_date, to_date):
		self.calls.append(("daily_sales", getdate(from_date), getdate(to_date)))
		if self.daily_errors:
			raise self.daily_errors.pop(0)
		return {d: r for d, r in self.daily.items() if getdate(from_date) <= d <= getdate(to_date)}

	def items(self, store_id, day):
		self.calls.append(("items", getdate(day)))
		if getdate(day) in self.items_errors:
			raise self.items_errors[getdate(day)]
		return self.items_by_day.get(getdate(day), [])

	def bills(self, store_id, day):
		self.calls.append(("bills", getdate(day)))
		return self.bills_by_day.get(getdate(day), [])


def trading_row(day, bills=5, net=91.47):
	return {
		"date": str(day),
		"grossSales": 93.47,
		"taxAmount": 4.02,
		"discountAmount": 2,
		"refundAmount": 0,
		"netSales": net,
		"transactionCount": bills,
	}


@patch("al_qubaisi_modifications.lithos_ledger.catch_up", lambda ctx: None)
@patch.object(frappe.db, "commit", lambda *a, **k: None)  # keep each test's writes inside its rollback
class TestSyncPipeline(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		company = frappe.get_all("Company", pluck="name", limit=1)
		if not company:
			raise cls.skipTest(cls, "needs a Company")
		cleanup_test_store()
		frappe.get_doc(
			{"doctype": "Lithos Store", "store_id": TEST_STORE, "company": company[0], "sync_enabled": 0}
		).insert(ignore_permissions=True)
		frappe.db.commit()  # survives the per-day rollbacks inside run_day

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()
		cleanup_test_store()
		frappe.db.commit()
		super().tearDownClass()

	def tearDown(self):
		frappe.db.rollback()

	def ctx(self, client):
		from al_qubaisi_modifications.lithos import RunContext, get_store_targets

		ctx = RunContext(None, frappe.get_single("LithosPOS Settings"), get_store_targets([TEST_STORE])[0])
		ctx._client = client
		return ctx

	def pull(self, client, from_date=DAY, to_date=DAY):
		from al_qubaisi_modifications.lithos import pull_store

		ctx = self.ctx(client)
		pull_store(ctx, getdate(from_date), getdate(to_date))
		return ctx

	def log(self, day=DAY):
		from al_qubaisi_modifications.lithos import log_name

		return frappe.get_doc("Lithos Sync Log", log_name(TEST_STORE, day))

	def test_zero_day_no_items_call(self):
		client = FakeClient(daily={})
		self.pull(client)
		self.assertEqual([c[0] for c in client.calls], ["daily_sales"])
		self.assertEqual(self.log().status, "No sales")

	def test_trading_but_no_items_holds(self):
		self.pull(FakeClient(daily={DAY: trading_row(DAY)}, items={DAY: []}, bills={DAY: []}))
		log = self.log()
		self.assertEqual(log.status, "Held")
		self.assertIn("returned no lines", log.hold_reason)
		self.assertEqual(log.adsr_transactions, 5)

	def test_hold_on_variance(self):
		rows = fixture("items_20261130.json")["data"]  # item net 80.45
		self.pull(
			FakeClient(
				daily={DAY: trading_row(DAY)}, items={DAY: rows}, bills={DAY: [{"taxableAmount": "80.39"}]}
			)
		)
		log = self.log()
		self.assertEqual(log.status, "Held")
		self.assertIn("variance 0.06", log.hold_reason)
		self.assertTrue(log.hold_reason.startswith("Item lines net"))  # listed before unmapped items
		self.assertEqual((log.adsr_expected_net, log.adsr_variance, log.adsr_bills), (80.39, 0.06, 1))
		self.assertEqual(log.adsr_gross_sales, 93.47)
		self.assertEqual(json.loads(log.payload)["Source"], "adsr-v1")
		saved = json.loads(log.daily_sales_payload)
		self.assertEqual(saved["bill_totals"]["taxable"], 80.39)
		self.assertNotIn("customer", log.daily_sales_payload)

	def test_within_tolerance_not_held_for_variance(self):
		rows = fixture("items_20261130.json")["data"]
		self.pull(
			FakeClient(
				daily={DAY: trading_row(DAY)}, items={DAY: rows}, bills={DAY: [{"taxableAmount": "80.40"}]}
			)
		)
		log = self.log()
		self.assertEqual(log.adsr_variance, 0.05)
		self.assertNotIn("Item lines net", log.hold_reason or "")

	def test_matching_bills_reconcile_exactly(self):
		self.pull(
			FakeClient(
				daily={DAY: trading_row(DAY)},
				items={DAY: fixture("items_20261130.json")["data"]},
				bills={DAY: fixture("sales_20261130.json")["data"]},
			)
		)
		log = self.log()
		self.assertEqual((log.adsr_expected_net, log.adsr_variance), (80.45, 0.0))
		self.assertNotIn("Item lines net", log.hold_reason or "")

	def test_permanent_error_stops_the_store(self):
		error = LithosAPIError(403, "partner.company_not_granted", "Merchant has not approved this app.")
		client = FakeClient(daily_errors=[error])
		ctx = self.pull(client, DAY, add_days(DAY, 40))  # two windows
		self.assertEqual(len(client.calls), 1)  # the second window is never requested
		self.assertIs(ctx.fatal, error)
		max_retries = frappe.db.get_single_value("LithosPOS Settings", "max_retries")
		for day in (DAY, add_days(DAY, 35)):
			log = self.log(day)
			self.assertEqual(log.status, "Failed")
			self.assertEqual(log.retry_count, max_retries)
			self.assertIn("partner.company_not_granted", log.message)
			self.assertIn("approved", log.message)

	def test_items_failure_fails_only_that_day(self):
		second = add_days(DAY, 1)
		down = LithosAPIError(503, "partner.api_key_unavailable", "try later")
		down.permanent = False
		client = FakeClient(
			daily={DAY: trading_row(DAY), second: {}},
			items={DAY: []},
			items_errors={DAY: down},
		)
		ctx = self.pull(client, DAY, second)
		self.assertIsNone(ctx.fatal)
		first = self.log()
		self.assertEqual((first.status, first.retry_count), ("Failed", 1))
		self.assertEqual(self.log(second).status, "No sales")

	def test_data_date_not_granted(self):
		granted = add_days(DAY, 2)
		error = LithosAPIError(
			403, "partner.data_date_not_granted", "Too early", {"grantedFrom": str(granted)}
		)
		client = FakeClient(daily_errors=[error])
		self.pull(client, DAY, add_days(DAY, 3))
		self.assertEqual(client.calls[1], ("daily_sales", granted, add_days(DAY, 3)))
		early = self.log()
		self.assertEqual(early.status, "Failed")
		self.assertIn("Sync From Date", early.message)
		self.assertEqual(self.log(granted).status, "No sales")

	def test_repost_legacy_payload(self):
		from al_qubaisi_modifications.lithos import repost_from_logs

		legacy = {
			"Date": str(DAY),
			"Type": "Sale",
			"Items": [{"Item": "LEGACY TEST ITEM XYZ", "Barcode": "", "Qty": 1, "Net": 10, "Tax": 0.5}],
		}
		frappe.get_doc(
			{
				"doctype": "Lithos Sync Log",
				"store": TEST_STORE,
				"posting_date": DAY,
				"status": "Held",
				"payload": json.dumps(legacy),
			}
		).insert(ignore_permissions=True)
		repost_from_logs(self.ctx(FakeClient()), DAY, DAY)
		log = self.log()
		self.assertEqual(log.status, "Held")  # the item is still unmapped
		self.assertIn("legacy day", log.message)
		self.assertNotIn("Item lines net", log.hold_reason)
		self.assertFalse(log.daily_sales_payload)

	def test_repost_adsr_payload_reconciles_again(self):
		from al_qubaisi_modifications.lithos import repost_from_logs

		group = to_group(DAY, fixture("items_20261130.json")["data"])
		saved = {"daily_sales": trading_row(DAY), "bill_totals": {"bills": 1, "taxable": 80.0}}
		frappe.get_doc(
			{
				"doctype": "Lithos Sync Log",
				"store": TEST_STORE,
				"posting_date": DAY,
				"status": "Held",
				"payload": json.dumps(group),
				"daily_sales_payload": json.dumps(saved),
			}
		).insert(ignore_permissions=True)
		client = FakeClient()
		repost_from_logs(self.ctx(client), DAY, DAY)
		self.assertEqual(client.calls, [])  # re-post never calls LithosPOS
		self.assertIn("variance 0.45", self.log().hold_reason)


def cleanup_test_store():
	frappe.db.delete("Lithos Sync Log", {"store": TEST_STORE})
	frappe.db.delete("Error Log", {"method": ("like", f"%{TEST_STORE}%")})
	if frappe.db.exists("Lithos Store", TEST_STORE):
		frappe.delete_doc("Lithos Store", TEST_STORE, force=True, ignore_permissions=True)
