# Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
# For license information, please see license.txt

"""Goods a store sends back to the factory.

The factory submits a return Delivery Note against the delivery the goods came on. That submits the
factory's credit note and the store's debit note (stock out of the store) for the same quantities,
all in one transaction: if either cannot be made, the return is not submitted. Cancelling the return
Delivery Note cancels both.

The store makes the return in LithosPOS as well: nothing is sent there.
"""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import flt

from al_qubaisi_modifications.lithos_supply import outlet_company

LINK = "custom_factory_return"  # on the credit note and debit note: the return Delivery Note
# The field on a return's line that names the original line
ORIGINAL_LINE = {"Sales Invoice": "sales_invoice_item", "Purchase Invoice": "purchase_invoice_item"}


@contextmanager
def as_system():
	"""A return spans two companies, and the factory user may not see the store's documents."""
	user = frappe.session.user
	frappe.set_user("Administrator")
	try:
		yield
	finally:
		frappe.set_user(user)


def delivery_note_before_submit(doc, method=None):
	if doc.is_return and outlet_company(doc.customer, doc.company):
		doc.issue_credit_note = 0  # made below; ERPNext's own would credit the store twice


def delivery_note_on_submit(doc, method=None):
	if not (doc.is_return and outlet_company(doc.customer, doc.company)):
		return
	with as_system():
		made = settle(doc)
	if made:
		doc.add_comment(
			"Comment",
			_("Submitted with this return: {0}.").format(
				", ".join(frappe.get_desk_link(d.doctype, d.name) for d in made)
			),
		)


def delivery_note_before_cancel(doc, method=None):
	if not doc.is_return:
		return
	with as_system():
		for doctype in ("Purchase Invoice", "Sales Invoice"):
			for name in frappe.get_all(doctype, filters={LINK: doc.name, "docstatus": 1}, pluck="name"):
				frappe.get_doc(doctype, name).cancel()


def sales_invoice_on_submit(doc, method=None):
	if doc.is_return and not doc.get(LINK) and outlet_company(doc.customer, doc.company):
		frappe.msgprint(
			_(
				"This credit note does not take goods out of the store's stock. If goods came back, cancel it and submit a return against the Delivery Note instead."
			),
			indicator="orange",
			alert=True,
		)


def settle(note):
	"""Submit the credit notes and debit notes for a return Delivery Note. Returns them."""
	wanted, items = {}, {}
	for row in note.items:
		if not row.dn_detail:
			frappe.throw(
				_("Row {0}: {1} is not linked to the original delivery. Create the return from the Delivery Note.").format(
					row.idx, row.item_code
				)
			)
		wanted[row.dn_detail] = wanted.get(row.dn_detail, 0) + abs(flt(row.stock_qty))
		items[row.dn_detail] = row.item_code

	lines, invoiced = received_lines(list(wanted))
	# Goods never invoiced were never received by the store: only the factory's stock moves.
	takes, over = allocate({line: qty for line, qty in wanted.items() if line in invoiced}, lines)
	if over:
		frappe.throw(
			_("More returned than the store received and has not sent back yet: {0}.").format(
				", ".join(f"{items[line]} {qty:g}" for line, qty in over.items())
			)
		)
	made = []
	for doctype, parent, line in (
		("Sales Invoice", "sales_invoice", "si_line"),
		("Purchase Invoice", "purchase_invoice", "pi_line"),
	):
		for source, quantities in by_document(takes, parent, line).items():
			made.append(submit_return(note, doctype, source, quantities))
	return made


def received_lines(dn_lines):
	"""(lines the store received for these Delivery Note lines, oldest first, each with what can still
	go back; the Delivery Note lines that were invoiced)."""
	lines, invoiced = [], set()
	for sold in frappe.get_all(
		"Sales Invoice Item",
		filters={"dn_detail": ("in", dn_lines), "docstatus": 1, "qty": (">", 0)},
		fields=["name", "parent", "dn_detail"],
		order_by="creation, idx",
	):
		invoiced.add(sold.dn_detail)
		for row in frappe.get_all(
			"Purchase Invoice Item",
			filters={"sales_invoice_item": sold.name, "docstatus": ("<", 2), "qty": (">", 0)},
			fields=["name", "parent", "docstatus", "stock_qty"],
			order_by="creation, idx",
		):
			if not row.docstatus:
				frappe.throw(
					_("The store has not submitted Purchase Invoice {0} for these goods yet. Submit it first, then this return.").format(
						row.parent
					)
				)
			lines.append(
				frappe._dict(
					dn_line=sold.dn_detail,
					sales_invoice=sold.parent,
					si_line=sold.name,
					purchase_invoice=row.parent,
					pi_line=row.name,
					left=flt(row.stock_qty) - returned_already(row.name),
				)
			)
	return lines, invoiced


def returned_already(pi_line):
	rows = frappe.get_all(
		"Purchase Invoice Item", filters={"purchase_invoice_item": pi_line, "docstatus": 1}, pluck="stock_qty"
	)
	return sum(abs(flt(qty)) for qty in rows)


def allocate(wanted, lines):
	"""Spread {Delivery Note line: quantity} over received lines. Returns (takes, what is left over)."""
	takes, over = [], {}
	for dn_line, qty in wanted.items():
		for line in lines:
			take = min(flt(qty), max(line.left, 0)) if line.dn_line == dn_line else 0
			if flt(take, 6) > 0:
				line.left -= take
				qty -= take
				takes.append((line, take))
		if flt(qty, 6) > 0:
			over[dn_line] = flt(qty, 6)
	return takes, over


def by_document(takes, parent, line):
	"""{original document: {its line: stock quantity}}"""
	grouped = {}
	for row, qty in takes:
		lines = grouped.setdefault(row[parent], {})
		lines[row[line]] = lines.get(row[line], 0) + qty
	return grouped


def submit_return(note, doctype, source, lines):
	"""A submitted return of ``source`` with only ``lines`` ({original line: stock quantity}) on it."""
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	target = make_return_doc(doctype, source)
	keep = []
	for row in target.items:
		stock_qty = lines.get(row.get(ORIGINAL_LINE[doctype]))
		if not stock_qty:
			continue
		row.qty = -flt(stock_qty / flt(row.conversion_factor or 1), row.precision("qty"))
		if doctype == "Purchase Invoice":
			row.received_qty, row.rejected_qty = row.qty, 0
		keep.append(row)
	if len(keep) != len(lines):
		frappe.throw(_("{0} has nothing left to return on some lines.").format(source))
	target.set("items", keep)
	target.update(
		{
			LINK: note.name,
			"set_posting_time": 1,
			"posting_date": note.posting_date,
			"posting_time": note.posting_time,
		}
	)
	target.insert()
	target.submit()
	return target
