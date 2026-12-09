# Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
# For license information, please see license.txt

"""Unit tests for the LithosPOS Full API client and the store-order parsing.

HTTP is mocked throughout. The flow through Sales Order, Delivery Note, Sales Invoice and the
outlet Purchase Invoice needs two companies set up for inter-company trade; it is exercised
against the local mock (lithos_local/mock_lithos.py), not here.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from al_qubaisi_modifications import lithos_full
from al_qubaisi_modifications.lithos_adsr import LithosAPIError
from al_qubaisi_modifications.lithos_full import (
	AUTH_CODE,
	CLIENT_CREDENTIALS,
	PURCH_RECEIVED,
	FullClient,
	normalise_item,
	normalise_order,
)
from al_qubaisi_modifications.lithos_store_orders import lines_hash
from al_qubaisi_modifications.tests.test_lithos_adsr import FakeResponse, FakeSettings

MERCHANT = "104271"


def settings(**overrides):
	values = {
		"base_url": "https://api.lithospos.com/v1",
		"full_client_id": "lp_app_sb_test",
		"_full_client_secret": "lp_sk_sb_secret",
		"_full_refresh_token": "lp_rt_sb_old",
		"full_auth_mode": CLIENT_CREDENTIALS,
		"full_merchant_id": MERCHANT,
		"requests_per_minute": 240,
	}
	values.update(overrides)
	return FakeSettings(values)


ORDER = {
	"id": 9912,
	"orderNo": 418,
	"storeId": 102,
	"supplierId": 77,
	"date": "2026-12-05",
	"reciveDate": "2026-12-07",
	"invoNo": "",
	"purchStatus": 0,
	"status": 1,
	"items": [
		{"id": 1, "itemId": 9101, "variantId": None, "item": "Burger Bun", "qty": "100", "rate": "0.80"},
		{"id": 2, "itemId": 9102, "variantId": 55, "item": "Chicken Patty", "qty": 50, "rate": 3.2},
	],
}


class TestNormalise(FrappeTestCase):
	def test_documented_fields(self):
		order = normalise_order(ORDER)
		self.assertEqual(
			(order.id, order.order_no, order.store_id, order.supplier_id), ("9912", "418", "102", "77")
		)
		self.assertFalse(order.voided)
		self.assertEqual(order.purch_status, 0)
		self.assertEqual(
			[(line.item_id, line.variant_id, line.qty) for line in order.lines],
			[("9101", "", 100.0), ("9102", "55", 50.0)],
		)
		self.assertEqual(order.lines[0].item_name, "Burger Bun")

	def test_voided_and_received(self):
		self.assertTrue(normalise_order({**ORDER, "status": 0}).voided)
		self.assertEqual(normalise_order({**ORDER, "purchStatus": "2"}).purch_status, PURCH_RECEIVED)

	def test_list_row_without_lines(self):
		row = {k: v for k, v in ORDER.items() if k != "items"}
		self.assertIsNone(normalise_order(row).lines)

	def test_alternative_keys(self):
		order = normalise_order(
			{
				"purchId": 7,
				"purchNo": "P7",
				"lines": [{"item": {"id": 3, "item": "Oil", "barcode": "123"}, "quantity": 2}],
			}
		)
		self.assertEqual((order.id, order.order_no), ("7", "P7"))
		self.assertEqual(
			(order.lines[0].item_id, order.lines[0].item_name, order.lines[0].barcode, order.lines[0].qty),
			("3", "Oil", "123", 2.0),
		)

	def test_real_sandbox_list_row(self):
		# GET /v1/purchase-orders as the LithosPOS sandbox answered it (merchant 14992, Dec 2026).
		raw = {
			"ID": 9001,
			"OrderNo": 9001,
			"InvNo": "PUR-9001",
			"Supplier": "Demo Wholesale Co.",
			"SupplierId": 9001,
			"Date": "2026-12-01 10:00:00",
			"ReciveDate": "2026-12-01 10:30:00",
			"StoreId": 1,
			"Status": "Done",
			"StatusCode": 1,
			"PurchStatus": 1,
			"Narration": "Demo purchase",
		}
		order = normalise_order(raw)
		self.assertEqual(
			(order.id, order.order_no, order.store_id, order.supplier_id, order.invoice_no),
			("9001", "9001", "1", "9001", "PUR-9001"),
		)
		self.assertEqual(order.date, "2026-12-01 10:00:00")
		self.assertEqual(order.narration, "Demo purchase")
		self.assertEqual(order.purch_status, 1)
		self.assertFalse(order.voided)
		self.assertIsNone(order.lines)
		self.assertTrue(normalise_order(dict(raw, StatusCode=0)).voided)

	def test_real_sandbox_single_order(self):
		# GET /v1/purchase-orders/9002 as the LithosPOS sandbox answered it (Dec 2026), trimmed.
		body = {
			"data": {
				"master": {
					"OrderNo": 53353, "InvNo": None, "Date": "2026-12-09 00:00:00", "SupplierId": 9001,
					"StoreId": 1, "PurchStatus": 0, "Status": 1, "Narration": "Store order",
				},
				"details": [
					{"ID": 9003, "PurchaseId": 9002, "ItemId": 9004, "Item": "Espresso Beans  ",
						"Barcode": "900000000004", "Sku": "ING-001", "Qty": 10, "Rate": 0.05, "VariantId": 0},
				],
				"expenses": [],
			}
		}
		client = MagicMock()
		client.get.return_value = body
		order = normalise_order(lithos_full.FullClient.purchase_order(client, "9002"))
		self.assertEqual((order.id, order.store_id, order.supplier_id), ("9002", "1", "9001"))
		self.assertEqual(order.purch_status, 0)
		self.assertFalse(order.voided)
		line = order.lines[0]
		self.assertEqual(
			(line.line_id, line.item_id, line.sku, line.item_name, line.barcode, line.qty, line.rate),
			("9003", "9004", "ING-001", "Espresso Beans", "900000000004", 10, 0.05),
		)

	def test_catalogue_item_and_variant(self):
		raw = {
			"id": 9102,
			"item": "Chicken Patty",
			"barcode": "",
			"ItemCode": "PATTY",
			"variants": [{"id": 55, "variant": "Large", "barcode": "910055", "ItemCode": "PATTY-L"}],
		}
		self.assertEqual(normalise_item(raw), ("Chicken Patty", "", "PATTY"))
		self.assertEqual(normalise_item(raw, "55"), ("Chicken Patty Large", "910055", "PATTY-L"))
		self.assertEqual(normalise_item(None), ("", "", ""))

	def test_lines_hash_follows_quantities(self):
		lines = normalise_order(ORDER).lines
		self.assertEqual(lines_hash(lines), lines_hash(normalise_order(ORDER).lines))
		changed = normalise_order(
			{**ORDER, "items": [{**ORDER["items"][0], "qty": 60}, ORDER["items"][1]]}
		).lines
		self.assertNotEqual(lines_hash(lines), lines_hash(changed))


@patch("al_qubaisi_modifications.lithos_full.throttle", lambda rpm: None)
class TestFullClient(FrappeTestCase):
	def setUp(self):
		frappe.cache().delete_value(f"{lithos_full.TOKEN_CACHE_KEY}:{MERCHANT}")

	def tearDown(self):
		frappe.cache().delete_value(f"{lithos_full.TOKEN_CACHE_KEY}:{MERCHANT}")

	def test_needs_credentials_and_merchant(self):
		with self.assertRaises(frappe.ValidationError):
			FullClient(settings(full_client_id=""))
		with self.assertRaises(frappe.ValidationError):
			FullClient(settings(full_merchant_id=""))

	def test_client_credentials_token_is_cached(self):
		client = FullClient(settings())
		with patch(
			"requests.post", return_value=FakeResponse(200, {"access_token": "at1", "expires_in": 900})
		) as post:
			self.assertEqual(client.token(), "at1")
			self.assertEqual(client.token(), "at1")
		self.assertEqual(post.call_count, 1)
		url, body = post.call_args.args[0], post.call_args.kwargs["data"]
		self.assertTrue(url.endswith("/v1/token"))
		self.assertEqual((body["grant_type"], body["merchant_id"]), ("client_credentials", MERCHANT))

	def test_refresh_token_rotation_is_saved(self):
		client = FullClient(settings(full_auth_mode=AUTH_CODE))
		reply = FakeResponse(200, {"access_token": "at2", "expires_in": 900, "refresh_token": "lp_rt_sb_new"})
		with (
			patch("requests.post", return_value=reply) as post,
			patch.object(lithos_full, "save_refresh_token") as save,
			patch("frappe.get_doc", return_value=settings(_full_refresh_token="lp_rt_sb_new")),
		):
			self.assertEqual(client.token(), "at2")
		self.assertTrue(post.call_args.args[0].endswith("/v1/oauth/token"))
		self.assertEqual(post.call_args.kwargs["data"]["refresh_token"], "lp_rt_sb_old")
		save.assert_called_once_with("lp_rt_sb_new")

	def test_not_connected(self):
		client = FullClient(settings(full_auth_mode=AUTH_CODE, _full_refresh_token=None))
		with self.assertRaises(LithosAPIError) as raised:
			client.token()
		self.assertEqual(raised.exception.code, "oauth.not_connected")

	def test_expired_access_token_is_renewed_once(self):
		client = FullClient(settings())
		tokens = iter(["old", "new"])
		replies = [
			FakeResponse(401, {"code": "oauth.token_invalid", "message": "expired"}),
			FakeResponse(200, {"data": {"id": 1}}),
		]
		with (
			patch.object(
				FullClient, "_mint", side_effect=lambda: {"access_token": next(tokens), "expires_in": 900}
			),
			patch.object(client.session, "get", side_effect=replies) as get,
		):
			self.assertEqual(client.purchase_order(1), {"id": 1})
		self.assertEqual(get.call_args_list[1].kwargs["headers"]["Authorization"], "Bearer new")

	def test_permanent_error_is_raised(self):
		client = FullClient(settings())
		with (
			patch.object(FullClient, "_mint", return_value={"access_token": "t", "expires_in": 900}),
			patch.object(
				client.session,
				"get",
				return_value=FakeResponse(403, {"code": "partner.scope_denied", "message": "no"}),
			),
		):
			with self.assertRaises(LithosAPIError) as raised:
				client.purchase_orders(102, 77, "2026-12-01", "2026-12-07")
		self.assertTrue(raised.exception.permanent)

	def test_purchase_orders_pages_and_filters(self):
		client = FullClient(settings())
		page1 = FakeResponse(200, {"data": [{"id": i} for i in range(100)], "meta": {"total": 101}})
		page2 = FakeResponse(200, {"data": [{"id": 100}], "meta": {"total": 101}})
		with (
			patch.object(FullClient, "_mint", return_value={"access_token": "t", "expires_in": 900}),
			patch.object(client.session, "get", side_effect=[page1, page2]) as get,
		):
			rows = client.purchase_orders(102, 77, "2026-12-01", "2026-12-07")
		self.assertEqual(len(rows), 101)
		params = get.call_args_list[0].kwargs["params"]
		self.assertEqual(
			(params["storeId"], params["supplierId"], params["fromDate"], params["includeVoided"]),
			("102", "77", "2026-12-01", "true"),
		)
		self.assertNotIn("companyId", params)

	def test_patch_sends_json(self):
		client = FullClient(settings())
		with (
			patch.object(FullClient, "_mint", return_value={"access_token": "t", "expires_in": 900}),
			patch.object(client.session, "patch", return_value=FakeResponse(200, {"data": {"id": 9912}})) as sent,
		):
			client.receive_purchase_order(9912, "SINV-0001", "2026-12-07")
		self.assertTrue(sent.call_args.args[0].endswith("/v1/purchase-orders/9912/receive"))
		self.assertEqual(sent.call_args.kwargs["json"], {"invoNo": "SINV-0001", "reciveDate": "2026-12-07"})
		self.assertEqual(sent.call_args.kwargs["headers"]["Authorization"], "Bearer t")


def store_order(**values):
	"""A Lithos Store Order as receipt_lines and push_receipt read it."""
	items = [
		frappe._dict(line_id="1", lithos_item_id="9101", variant_id="", item_code="BUN", qty=100, received_qty=90),
		frappe._dict(line_id="2", lithos_item_id="9102", variant_id="55", item_code="PATTY", qty=50, received_qty=0),
	]
	doc = SimpleNamespace(
		name="LSO-104271-9912",
		lithos_po_id="9912",
		items=items,
		supplier_invoice_no="SINV-0001",
		sales_order="SO-0001",
		received_on="2026-12-07",
	)
	doc.__dict__.update(values)
	return doc


class TestReceiptToLithos(FrappeTestCase):
	def test_lines_carry_received_quantities_and_ids(self):
		from al_qubaisi_modifications.lithos_store_orders import receipt_lines

		lines = receipt_lines(store_order(), normalise_order(ORDER))
		self.assertEqual(
			lines,
			[
				{"id": 1, "itemId": 9101, "variantId": 0, "qty": 90, "rate": 0.8, "taxableAmount": 72.0},
				# Nothing arrived: kept at 0, since a line left out of a PATCH is deleted.
				{"id": 2, "itemId": 9102, "variantId": 55, "qty": 0, "rate": 3.2, "taxableAmount": 0.0},
			],
		)

	def test_patches_quantities_then_receives(self):
		from al_qubaisi_modifications import lithos_store_orders as so

		client = MagicMock()
		client.purchase_order.return_value = ORDER
		doc = store_order()
		with patch.object(so, "store_order_settings", return_value=True), patch("frappe.get_doc"):
			so.push_receipt(doc, client)
		self.assertEqual(doc.lithos_receipt, so.RECEIPT_SENT)
		self.assertEqual(client.method_calls[1].args[0], "9912")
		self.assertEqual([line["qty"] for line in client.method_calls[1].args[1]["items"]], [90, 0])
		client.receive_purchase_order.assert_called_once_with("9912", "SINV-0001", "2026-12-07")
		self.assertEqual(
			[c[0] for c in client.method_calls],
			["purchase_order", "update_purchase_order", "receive_purchase_order"],
		)

	def test_already_received_or_voided_is_not_written(self):
		from al_qubaisi_modifications import lithos_store_orders as so

		for raw, expected in (
			({**ORDER, "purchStatus": PURCH_RECEIVED}, so.RECEIPT_SENT),
			({**ORDER, "status": 0}, so.RECEIPT_NOT_NEEDED),
		):
			client = MagicMock()
			client.purchase_order.return_value = raw
			doc = store_order()
			with patch.object(so, "store_order_settings", return_value=True):
				so.push_receipt(doc, client)
			self.assertEqual(doc.lithos_receipt, expected)
			client.update_purchase_order.assert_not_called()
			client.receive_purchase_order.assert_not_called()

	def test_confirmation_note_is_added_once(self):
		from al_qubaisi_modifications import lithos_store_orders as so

		sales_order = frappe._dict(name="SO-0001", delivery_date="2026-12-09")
		client = MagicMock()
		client.purchase_order.return_value = {**ORDER, "narration": "urgent"}
		with patch.object(so, "store_order_settings", return_value=True):
			so.note_confirmation_in_lithos(store_order(), sales_order, client)
		body = client.update_purchase_order.call_args.args[1]
		self.assertEqual(list(body), ["narration"])
		self.assertTrue(body["narration"].startswith("urgent | Confirmed by factory: SO-0001"))

		client = MagicMock()
		client.purchase_order.return_value = {**ORDER, "narration": "Confirmed by factory: SO-0001"}
		with patch.object(so, "store_order_settings", return_value=True):
			so.note_confirmation_in_lithos(store_order(), sales_order, client)
		client.update_purchase_order.assert_not_called()


class TestPullNew(FrappeTestCase):
	def test_only_new_orders_of_known_stores(self):
		from al_qubaisi_modifications import lithos_store_orders as so

		raws = [
			{**ORDER, "id": 1, "storeId": 102},  # new: processed
			{**ORDER, "id": 2, "storeId": 999},  # a store ERPNext does not pull for
			{**ORDER, "id": 3, "storeId": 102, "status": 0},  # voided before anyone saw it
			{**ORDER, "id": 4, "storeId": 102},  # already in ERPNext
			{**ORDER, "id": 5, "storeId": 102, "supplierId": 78},  # another supplier
		]
		client = MagicMock()
		client.purchase_orders.return_value = raws
		conf = frappe._dict(full_merchant_id=MERCHANT, factory_supplier_id="77", store_orders_from_date="2026-01-01")
		store = frappe._dict(name="102", company="Test Outlet")
		with (
			patch.object(so, "stores_to_pull", return_value=[store]),
			patch.object(so, "process_safely") as process,
			patch.object(so, "notify_new_drafts"),
			patch("frappe.db.exists", side_effect=lambda doctype, name: name.endswith("-4")),
		):
			so._pull_new(conf, client)
		self.assertEqual([c.args[2].id for c in process.call_args_list], ["1"])
		self.assertIsNone(client.purchase_orders.call_args.args[0])  # one call, every store
