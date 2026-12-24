# Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
# For license information, please see license.txt

"""Unit tests for spreading a return over what the store received.

The flow through the documents needs two inter-company companies; it is exercised on the local demo
site (lithos_local/store_returns_e2e.py), not here.
"""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from al_qubaisi_modifications import store_returns as sr


class TestAllocate(FrappeTestCase):
	def lines(self):
		return [
			frappe._dict(dn_line="d1", pi="A", pi_line="a1", left=5),
			frappe._dict(dn_line="d1", pi="B", pi_line="b1", left=5),
			frappe._dict(dn_line="d2", pi="A", pi_line="a2", left=2),
		]

	def test_spreads_over_receipts(self):
		takes, over = sr.allocate({"d1": 8, "d2": 1}, self.lines(), "dn_line")
		self.assertEqual(over, {})
		self.assertEqual(sr.by_document(takes, "pi", "pi_line"), {"A": {"a1": 5, "a2": 1}, "B": {"b1": 3}})

	def test_reports_what_was_never_received(self):
		_takes, over = sr.allocate({"d1": 11, "d3": 1}, self.lines(), "dn_line")
		self.assertEqual(over, {"d1": 1, "d3": 1})


class TestOnlyOutletReturns(FrappeTestCase):
	def test_other_deliveries_are_left_alone(self):
		for is_return, outlet in ((0, "Outlet"), (1, None)):
			note = frappe._dict(is_return=is_return, customer="C", company="F", issue_credit_note=1)
			with patch.object(sr, "outlet_company", return_value=outlet), patch.object(sr, "settle") as settle:
				sr.delivery_note_before_validate(note)
				sr.delivery_note_on_submit(note)
			settle.assert_not_called()
			self.assertEqual(note.issue_credit_note, 1)

	def test_quantities_may_be_typed_either_way(self):
		rows = [frappe._dict(qty=4), frappe._dict(qty=-2)]
		note = SimpleNamespace(is_return=1, customer="C", company="F", issue_credit_note=1, items=rows)
		with patch.object(sr, "outlet_company", return_value="Outlet"):
			sr.delivery_note_before_validate(note)
		self.assertEqual([row.qty for row in rows], [-4, -2])
		self.assertEqual(note.issue_credit_note, 0)
