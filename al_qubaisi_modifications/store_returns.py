# Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
# For license information, please see license.txt

"""Goods a store sends back to the factory.

The factory submits a return Delivery Note, made from the delivery the goods came on or, when nobody
knows it, with Store Return in the Delivery Note list: then the store's latest receipts of each item
are returned from, newest first. That submits the
factory's credit note and the store's debit note (stock out of the store) for the same quantities,
all in one transaction: if either cannot be made, the return is not submitted. Cancelling the return
Delivery Note cancels both.

The store makes the return in LithosPOS as well: nothing is sent there.
"""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import flt, get_link_to_form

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


def delivery_note_before_validate(doc, method=None):
	if not (doc.is_return and outlet_company(doc.customer, doc.company)):
		return
	doc.issue_credit_note = 0  # made below; ERPNext's own would credit the store twice
	for row in doc.items:
		row.qty = -abs(flt(row.qty))  # ERPNext wants returns negative; people type what they counted


def delivery_note_on_submit(doc, method=None):
	if not (doc.is_return and outlet_company(doc.customer, doc.company)):
		return
	notices = len(frappe.local.message_log)
	with as_system():
		made = settle(doc)
	del frappe.local.message_log[notices:]  # ERPNext's reconciliation hints, several per invoice
	if made:
		message = _("Submitted with this return: {0}.").format(
			", ".join(f"{_(d.doctype)} {get_link_to_form(d.doctype, d.name)}" for d in made)
		)
		doc.add_comment("Comment", message)
		frappe.msgprint(message, title=_("Store return complete"), indicator="green")


def delivery_note_before_cancel(doc, method=None):
	if not doc.is_return:
		return
	with as_system():
		for doctype in ("Purchase Invoice", "Sales Invoice"):
			for name in frappe.get_all(doctype, filters={LINK: doc.name, "docstatus": 1}, pluck="name"):
				frappe.get_doc(doctype, name).cancel()


def sales_invoice_on_submit(doc, method=None):
	if doc.is_return and not doc.get(LINK) and outlet_company(doc.customer, doc.company):
		for note in {row.delivery_note for row in doc.items if row.delivery_note}:
			# ERPNext still offers Create > Credit Note on a return that already has one.
			if credit := frappe.db.get_value("Sales Invoice", {LINK: note, "docstatus": 1}):
				frappe.throw(_("Return {0} already has credit note {1}.").format(note, credit))
		frappe.msgprint(
			_(
				"This credit note does not take goods out of the store's stock. If goods came back, cancel it and submit a return against the Delivery Note instead."
			),
			indicator="orange",
			alert=True,
		)


def settle(note):
	"""Submit the credit notes and debit notes for a return Delivery Note. Returns them."""
	key = "dn_detail" if note.return_against else "item_code"
	wanted, items = {}, {}
	for row in note.items:
		if not row.get(key):
			frappe.throw(
				_("Row {0}: {1} is not on Delivery Note {2}. Remove it, or use Store Return in the Delivery Note list.").format(
					row.idx, row.item_code, note.return_against
				)
			)
		wanted[row.get(key)] = wanted.get(row.get(key), 0) + abs(flt(row.stock_qty))
		items[row.get(key)] = row.item_code

	if note.return_against:
		lines, invoiced = received_lines(list(wanted))
		# Goods never invoiced were never received by the store: only the factory's stock moves.
		wanted = {line: qty for line, qty in wanted.items() if line in invoiced}
	else:
		lines = [line for item_code, qty in wanted.items() for line in latest_lines(note, item_code, qty)]
	takes, over = allocate(wanted, lines, "dn_line" if note.return_against else "item_code")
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
		fields=["name", "parent", "dn_detail", "item_code", "stock_qty"],
		order_by="creation, idx",
	):
		invoiced.add(sold.dn_detail)
		for line in purchase_lines(sold):
			if not line.docstatus:
				frappe.throw(
					_("The store has not submitted Purchase Invoice {0} for these goods yet. Submit it first, then this return.").format(
						line.purchase_invoice
					)
				)
			lines.append(line)
	return lines, invoiced


def latest_lines(note, item_code, qty):
	"""The store's latest receipts of an item, newest first, as many as it takes to cover ``qty``."""
	if any(frappe.get_cached_value("Item", item_code, ["has_batch_no", "has_serial_no"])):
		frappe.throw(
			_("{0} is tracked by batch or serial number: make its return from the Delivery Note it came on.").format(item_code)
		)
	invoice, row = frappe.qb.DocType("Sales Invoice"), frappe.qb.DocType("Sales Invoice Item")
	sold_lines = (
		frappe.qb.from_(row)
		.inner_join(invoice)
		.on(row.parent == invoice.name)
		.select(row.name, row.parent, row.dn_detail, row.item_code, row.stock_qty)
		.where(
			(invoice.docstatus == 1)
			& (invoice.is_return == 0)
			& (invoice.customer == note.customer)
			& (invoice.company == note.company)
			& (invoice.posting_date <= note.posting_date)
			& (row.item_code == item_code)
		)
		.orderby(invoice.posting_date, invoice.creation, order=frappe.qb.desc)
		.orderby(row.idx)
	).run(as_dict=True)
	lines = []
	for sold in sold_lines:
		for line in purchase_lines(sold):
			if line.docstatus and line.left > 0:
				lines.append(line)
				qty -= line.left
		if flt(qty, 6) <= 0:
			break
	return lines


def purchase_lines(sold):
	"""What the store booked in for a Sales Invoice line, and how much of it can still go back."""
	credit_left = flt(sold.stock_qty) - returned_already("Sales Invoice", sold.name)
	return [
		frappe._dict(
			docstatus=row.docstatus,
			item_code=sold.item_code,
			dn_line=sold.dn_detail,
			sales_invoice=sold.parent,
			si_line=sold.name,
			purchase_invoice=row.parent,
			pi_line=row.name,
			left=min(credit_left, flt(row.stock_qty) - returned_already("Purchase Invoice", row.name)),
		)
		for row in frappe.get_all(
			"Purchase Invoice Item",
			filters={"sales_invoice_item": sold.name, "docstatus": ("<", 2), "qty": (">", 0)},
			fields=["name", "parent", "docstatus", "stock_qty"],
			order_by="creation, idx",
		)
	]


def returned_already(doctype, line):
	rows = frappe.get_all(
		f"{doctype} Item", filters={ORIGINAL_LINE[doctype]: line, "docstatus": 1}, pluck="stock_qty"
	)
	return sum(abs(flt(qty)) for qty in rows)


def allocate(wanted, lines, key):
	"""Spread quantities over received lines whose ``key`` matches. Returns (takes, what is left over)."""
	takes, over = [], {}
	for value, qty in wanted.items():
		for line in lines:
			take = min(flt(qty), max(line.left, 0)) if line[key] == value else 0
			if flt(take, 6) > 0:
				line.left -= take
				qty -= take
				takes.append((line, take))
		if flt(qty, 6) > 0:
			over[value] = flt(qty, 6)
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
