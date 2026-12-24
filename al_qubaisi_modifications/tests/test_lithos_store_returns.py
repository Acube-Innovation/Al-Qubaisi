# Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
# For license information, please see license.txt

"""Unit tests for reading LithosPOS purchase returns and spreading them over what was received.

The flow through the three ERPNext documents needs two inter-company companies; it is exercised
against the local mock (lithos_local/store_returns_e2e.py), not here.
"""

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from al_qubaisi_modifications import lithos_store_returns as sr
from al_qubaisi_modifications.lithos_adsr import LithosAPIError
from al_qubaisi_modifications.lithos_full import FullClient, normalise_return, returns_seen
from al_qubaisi_modifications.tests.test_lithos_store_orders import MERCHANT, ORDER, settings

RETURN = {
	"ID": 301,
	"Type": 1,
	"PurchId": 9912,
	"StoreId": 102,
	"SupplierId": 77,
	"Date": "2026-12-20",
	"StatusCode": 1,
	"items": [{"id": 1, "itemId": 9101, "item": "Burger Bun", "qty": -5, "rate": 0.8}],
}


class TestReadReturns(FrappeTestCase):
	def test_return_row(self):
		row = normalise_return(RETURN)
		self.assertEqual((row.id, row.po_id, row.store_id, row.voided), ("301", "9912", "102", False))
		self.assertEqual([(line.item_id, line.qty) for line in row.lines], [("9101", 5)])
		self.assertTrue(normalise_return({**RETURN, "StatusCode": 0}).voided)

	def test_returned_qty_wins_over_bought_qty(self):
		row = normalise_return({**RETURN, "items": [{"itemId": 9101, "qty": 100, "returnQty": 5}]})
		self.assertEqual(row.lines[0].qty, 5)

	def test_row_without_items(self):
		self.assertEqual(normalise_return({k: v for k, v in RETURN.items() if k != "items"}).lines, [])

	def test_only_returns_are_taken_from_the_transactions_view(self):
		client = FullClient(settings())
		with patch.object(client, "get", return_value={"data": [{**ORDER, "Type": 0}, RETURN, ORDER]}) as get:
			self.assertEqual(client.purchase_returns(None, 77, "2026-12-01", "2026-12-21"), [RETURN])
		self.assertEqual(get.call_args.kwargs["transactions"], "true")

	def test_settings_check_reports_names_not_values(self):
		client, conf = MagicMock(), frappe._dict(factory_supplier_id="77")
		client.purchase_transactions.return_value = [{**ORDER, "Type": 0}, RETURN]
		seen = returns_seen(client, conf, "102")
		self.assertEqual(seen["returns"], 1)
		self.assertIn("items[].itemId", seen["returns_note"])
		self.assertNotIn("Burger Bun", seen["returns_note"])
		client.purchase_transactions.return_value = [ORDER]  # LithosPOS ignored the parameter
		self.assertIsNone(returns_seen(client, conf, "102")["returns"])
		client.purchase_transactions.side_effect = LithosAPIError(403, "partner.scope_denied", "no")
		self.assertIsNone(returns_seen(client, conf, "102")["returns"])

	def test_settings_check_opens_a_return_without_items(self):
		client, conf = MagicMock(), frappe._dict(factory_supplier_id="77")
		header = {"Type": 1, "Id": 301, "OrderNo": 8, "StoreId": 102}
		client.purchase_transactions.return_value = [header]
		client.purchase_order.return_value = {"orderNo": 9, "storeId": 102, "details": [{"Item": "Burger Bun"}]}
		note = returns_seen(client, conf, "102")["returns_note"]
		client.purchase_order.assert_called_once_with("301")
		for part in ("OrderNo DIFFERENT", "StoreId same", "details[].Item"):
			self.assertIn(part, note)
		self.assertNotIn("Burger Bun", note)
		client.purchase_order.side_effect = LithosAPIError(404, "not_found", "no such order")
		self.assertIn("no such order", returns_seen(client, conf, "102")["returns_note"])


class TestPullReturns(FrappeTestCase):
	def pull(self, raws, from_date="2026-01-01"):
		puller = MagicMock(merchant_id=MERCHANT)
		puller.settings = frappe._dict(factory_supplier_id="77", store_returns_from_date=from_date)
		puller.client.purchase_returns.return_value = raws
		with (
			patch.object(sr, "safely") as safely,
			patch.object(sr, "today", return_value="2026-12-21"),
			patch("frappe.get_all", return_value=[]),
			patch("frappe.db.exists", return_value=None),
			patch("frappe.log_error"),
		):
			sr.pull_returns(puller, [frappe._dict(name="102")])
		return puller, [call.args[0] for call in safely.call_args_list]

	def test_only_this_factorys_new_returns(self):
		_puller, names = self.pull(
			[
				RETURN,
				{**RETURN, "ID": 302, "StoreId": 999},  # a store ERPNext does not pull for
				{**RETURN, "ID": 303, "SupplierId": 78},  # another supplier
				{**RETURN, "ID": 304, "StatusCode": 0},  # voided before anyone saw it
				{**RETURN, "ID": None},  # nothing to know it by
			]
		)
		self.assertEqual(names, [f"LSR-{MERCHANT}-301"])

	def test_off_until_a_date_is_set(self):
		puller, names = self.pull([RETURN], from_date=None)
		puller.client.purchase_returns.assert_not_called()
		self.assertEqual(names, [])


class TestHeaderOnlyReturns(FrappeTestCase):
	"""LithosPOS sends no items: what a person entered is only drafted when they press Try Again."""

	def move_on(self, manual):
		raw = {k: v for k, v in RETURN.items() if k != "items"}
		doc = frappe._dict(status=sr.HELD, raw=frappe.as_json(raw), store="102", store_order="LSO-1")
		with (
			patch("frappe.get_doc", return_value=doc),
			patch.object(sr, "documents", return_value=[]),
			patch.object(sr, "delete_drafts"),
			patch.object(sr, "set_lines") as set_lines,
			patch.object(sr, "draft") as draft,
		):
			sr.move_on("LSR-1", puller=MagicMock(), manual=manual)
		set_lines.assert_not_called()
		self.assertEqual(doc.store_order, "LSO-1")
		return draft.called

	def test_drafted_by_a_person_only(self):
		self.assertFalse(self.move_on(manual=False))
		self.assertTrue(self.move_on(manual=True))


class TestAllocate(FrappeTestCase):
	def lines(self):
		return [
			frappe._dict(item_code="BUN", pi="A", pi_line="a1", left=5),
			frappe._dict(item_code="BUN", pi="B", pi_line="b1", left=5),
			frappe._dict(item_code="PATTY", pi="A", pi_line="a2", left=2),
		]

	def test_spreads_over_receipts(self):
		takes, over = sr.allocate({"BUN": 8, "PATTY": 1}, self.lines(), "item_code")
		self.assertEqual(over, {})
		self.assertEqual(sr.by_document(takes, "pi", "pi_line"), {"A": {"a1": 5, "a2": 1}, "B": {"b1": 3}})

	def test_reports_what_was_never_received(self):
		_takes, over = sr.allocate({"BUN": 11, "CHEESE": 1}, self.lines(), "item_code")
		self.assertEqual(over, {"BUN": 1, "CHEESE": 1})
