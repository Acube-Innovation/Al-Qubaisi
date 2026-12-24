# Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
# For license information, please see license.txt

"""Goods a store sends back to the factory, returned in LithosPOS and settled in ERPNext.

1. The store opens the received purchase order in LithosPOS and presses Return. The 15-minute
   pull (lithos_store_orders.pull_all) reads returns from the purchase-order list's transactions
   view. The API cannot create or change a return, so nothing is written back.
2. Each return becomes one Lithos Store Return, with drafts against the original documents: the
   factory's return Delivery Note (stock back in) and the store's debit note (stock out).
3. The factory counts the goods, corrects the return Delivery Note and submits it. The factory's
   credit note and the store's debit note are then submitted with the counted quantities,
   together or not at all.

Real rows (seen 2026-12-24) are headers only: no items, and an OrderNo that may be the return's own
number. Such a return is Held until a person picks the Store Order, enters the items and presses
Try Again; the pull never drafts it or touches what they entered. Should LithosPOS send items,
``normalise_return`` reads them and the return is drafted by itself. Returns are off until Pull Returns Dated From is set.
"""

import json
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import add_days, flt, getdate, now_datetime, strip_html, today

from al_qubaisi_modifications.al_qubaisi_modifications.doctype.lithos_store_order.lithos_store_order import (
	order_name,
)
from al_qubaisi_modifications.al_qubaisi_modifications.doctype.lithos_store_return.lithos_store_return import (
	return_name,
)
from al_qubaisi_modifications.lithos_adsr import LithosAPIError
from al_qubaisi_modifications.lithos_full import normalise_return

HELD, WAITING, RETURNED, VOIDED, FAILED = "Held", "Waiting for Factory", "Returned", "Voided", "Failed"
FINAL = (RETURNED, VOIDED)
LINK = "custom_lithos_store_return"
# The field on a return's line that names the original line
ORIGINAL_LINE = {
	"Delivery Note": "dn_detail",
	"Sales Invoice": "sales_invoice_item",
	"Purchase Invoice": "purchase_invoice_item",
}


class Hold(Exception):
	"""The return cannot go on yet, and why."""


@contextmanager
def as_system():
	"""A return spans two companies, and nobody at either may see the other's documents."""
	user = frappe.session.user
	frappe.set_user("Administrator")
	try:
		yield
	finally:
		frappe.set_user(user)


# -- pulling -------------------------------------------------------------------


def pull_returns(puller, stores):
	"""Record every store's returns to the factory and move the open ones on."""
	from al_qubaisi_modifications.lithos_store_orders import LIST_WINDOW_DAYS

	settings = puller.settings
	if not settings.store_returns_from_date:
		return
	to_date = getdate(today())
	from_date = max(getdate(settings.store_returns_from_date), add_days(to_date, -LIST_WINDOW_DAYS))
	stores = {str(store.name): store for store in stores}
	try:
		raws = puller.client.purchase_returns(None, settings.factory_supplier_id, from_date, to_date)
	except LithosAPIError as e:
		frappe.log_error(title="LithosPOS store returns", message=str(e))
		raws = []

	for raw in raws:
		row = normalise_return(raw)
		store = stores.get(row.store_id)
		if not store or (row.supplier_id and row.supplier_id != str(settings.factory_supplier_id).strip()):
			continue
		if row.date and getdate(row.date) < getdate(settings.store_returns_from_date):
			continue
		if not row.id:
			frappe.log_error(title="LithosPOS store return without an id", message=json.dumps(raw, default=str))
			continue
		name = return_name(puller.merchant_id, row.id)
		if not (row.voided and not frappe.db.exists("Lithos Store Return", name)):
			safely(name, lambda row=row, store=store: record(puller, store, row), store, row)

	# Held ones may have what they were waiting for by now, and a settlement that failed is tried again.
	for name in frappe.get_all("Lithos Store Return", filters={"status": ("in", (HELD, FAILED))}, pluck="name"):
		safely(name, lambda name=name: move_on(name, puller=puller))


def safely(name, step, store=None, row=None):
	"""Run one step in its own transaction; a failure is kept on the return, never raised."""
	frappe.db.savepoint("lithos_store_return")
	try:
		with as_system():
			step()
	except Exception as e:
		try:
			frappe.db.rollback(save_point="lithos_store_return")
		except Exception:
			frappe.db.rollback()  # a commit on the way (a refreshed token) ended the savepoint
		held = isinstance(e, Hold)
		if not held:
			frappe.log_error(title=f"LithosPOS store return {name}", message=frappe.get_traceback(with_context=True))
		values = {"status": HELD if held else FAILED, "message": strip_html(str(e))[:500]}
		if frappe.db.exists("Lithos Store Return", name):
			frappe.db.set_value("Lithos Store Return", name, values)
		elif store and row:
			doc = new_return(name, store, row)
			doc.update(values)
			doc.insert(ignore_permissions=True)
	frappe.db.commit()


def new_return(name, store, row):
	doc = frappe.new_doc("Lithos Store Return")
	doc.flags.merchant_id = name.split("-")[1]
	doc.update(
		{
			"lithos_return_id": row.id,
			"return_no": row.return_no or row.id,
			"store": store.name,
			"outlet_company": store.company,
			"branch": store.branch,
			"return_date": getdate(row.date) if row.date else None,
			"raw": json.dumps(row.raw, indent=1, default=str),
		}
	)
	return doc


def record(puller, store, row):
	"""The return as LithosPOS has it now, then as far as it can go."""
	from al_qubaisi_modifications.lithos_store_orders import lines_hash

	name = return_name(puller.merchant_id, row.id)
	exists = frappe.db.exists("Lithos Store Return", name)
	doc = frappe.get_doc("Lithos Store Return", name) if exists else new_return(name, store, row)
	if doc.status == VOIDED or (doc.status == RETURNED and not row.voided):
		return
	doc.raw = json.dumps(row.raw, indent=1, default=str)
	doc.last_pulled = now_datetime()
	if row.voided:
		void(doc)
		doc.save(ignore_permissions=True)
		return
	if not row.lines:
		if not exists:
			doc.message = no_items()
			doc.save(ignore_permissions=True)
		return  # a person fills it in: saving it here would clash with their open form
	new_hash = lines_hash(row.lines)
	changed = exists and new_hash != doc.lines_hash
	doc.lines_hash = new_hash
	doc.store_order = find_order(puller.merchant_id, store, row)
	set_lines(puller, doc, store, row.lines)
	doc.save(ignore_permissions=True)
	if changed and doc.status == WAITING and not documents(doc.name, "Delivery Note", 1):
		delete_drafts(doc)
		doc.db_set("status", HELD)
	if doc.status == HELD:
		# Kept even when it cannot go on: the savepoint around this would drop the record too.
		try:
			frappe.db.savepoint("lithos_return_draft")
			draft(doc)
		except Hold as e:
			frappe.db.rollback(save_point="lithos_return_draft")
			doc.db_set({"status": HELD, "message": strip_html(str(e))[:500]})


def no_items():
	return _(
		"LithosPOS sent no items for this return. Choose the Store Order, enter the items and quantities, save, then press Try Again."
	)


def find_order(merchant_id, store, row):
	"""The store order returned from: by LithosPOS id, else by an order number only one order has."""
	if row.po_id and frappe.db.exists("Lithos Store Order", order_name(merchant_id, row.po_id)):
		return order_name(merchant_id, row.po_id)
	if not row.order_no:
		return None
	found = frappe.get_all(
		"Lithos Store Order", filters={"store": store.name, "order_no": row.order_no}, pluck="name", limit=2
	)
	return found[0] if len(found) == 1 else None


def set_lines(puller, doc, store, lines):
	from al_qubaisi_modifications.lithos_store_orders import resolve_item

	ordered = {}
	if doc.store_order:
		for line in frappe.get_doc("Lithos Store Order", doc.store_order).items:
			ordered[(line.lithos_item_id, line.variant_id or "")] = line.item_code
	doc.set("items", [])
	for line in lines or []:
		name, barcode, sku = line.item_name, line.barcode, line.sku
		item_code = ordered.get((line.item_id, line.variant_id or ""))
		if not item_code:
			if line.item_id and not (name and (barcode or sku)):
				c_name, c_barcode, c_sku = puller.catalogue(line.item_id, line.variant_id)
				name, barcode, sku = name or c_name, barcode or c_barcode, sku or c_sku
			item_code = resolve_item(puller, store, name, barcode, sku)
		doc.append(
			"items",
			{
				"lithos_item_id": line.item_id,
				"line_id": line.line_id,
				"variant_id": line.variant_id,
				"lithos_item_name": name,
				"barcode": barcode,
				"lithos_sku": sku,
				"item_code": item_code,
				"qty": line.qty,
				"rate": line.rate,
			},
		)


def move_on(name, puller=None, manual=False):
	"""Take an open return to its next step, from what is recorded on it."""
	doc = frappe.get_doc("Lithos Store Return", name)
	if doc.status in FINAL:
		return
	counted = documents(name, "Delivery Note", 1)
	if documents(name, "Delivery Note", 0) or (doc.status == FAILED and not counted and not manual):
		return  # with the factory, or a person deleted the draft: only Try Again makes another
	if documents(name, "Sales Invoice", 1) or documents(name, "Purchase Invoice", 1):
		# Settled once already, then a return Delivery Note was cancelled: never credit it twice.
		raise Hold(_("Its credit note or debit note is still submitted. Cancel them first."))
	if counted:
		settle(doc)
		return
	row = normalise_return(json.loads(doc.raw))
	if not row.lines and not manual:
		return  # entered by hand, perhaps only half of it yet: Try Again says it is ready
	delete_drafts(doc)  # a debit note left from a draft return somebody deleted
	if puller and row.lines:
		store = frappe.get_doc("Lithos Store", doc.store)
		doc.store_order = find_order(puller.merchant_id, store, row)
		set_lines(puller, doc, store, row.lines)
		doc.save(ignore_permissions=True)
	draft(doc)


def retry(name):
	from al_qubaisi_modifications.lithos_store_orders import LOCK, Puller, store_order_settings
	from frappe.utils.synchronization import filelock

	settings = store_order_settings()
	if not settings:
		frappe.throw(_("Turn on Pull Store Purchase Orders in LithosPOS Settings first."))
	with filelock(LOCK, timeout=60):
		safely(name, lambda: move_on(name, puller=Puller(settings), manual=True))
	return frappe.db.get_value("Lithos Store Return", name, "status")


# -- the original documents ----------------------------------------------------


def documents(name, doctype, docstatus):
	return frappe.get_all(doctype, filters={LINK: name, "docstatus": docstatus}, pluck="name", order_by="creation")


def returned_already(doctype, line, but_not):
	"""Stock quantity of an original line on other returns, drafts included."""
	parent, child = frappe.qb.DocType(doctype), frappe.qb.DocType(f"{doctype} Item")
	rows = (
		frappe.qb.from_(child)
		.inner_join(parent)
		.on(child.parent == parent.name)
		.select(child.stock_qty, parent[LINK])
		.where((parent.is_return == 1) & (parent.docstatus < 2) & (child[ORIGINAL_LINE[doctype]] == line))
	).run()
	return sum(abs(flt(qty)) for qty, link in rows if link != but_not)


def received_lines(doc):
	"""Lines the store received on this order, newest last, each with the factory lines behind it
	and what can still go back."""
	from al_qubaisi_modifications.lithos_store_orders import invoices_of

	sales_order = frappe.db.get_value("Lithos Store Order", doc.store_order, "sales_order")
	if not sales_order:
		return []
	_sales, purchase = invoices_of(sales_order)
	lines = []
	for sales_invoice, purchase_invoices in purchase.items():
		sold = {
			row.name: row
			for row in frappe.get_all(
				"Sales Invoice Item",
				filters={"parent": sales_invoice, "sales_order": sales_order},
				fields=["name", "delivery_note", "dn_detail"],
			)
		}
		for pi in purchase_invoices:
			if pi.docstatus != 1:
				continue
			for row in frappe.get_all(
				"Purchase Invoice Item",
				filters={"parent": pi.name, "sales_invoice_item": ("in", list(sold) or [""])},
				fields=["name", "item_code", "stock_qty", "sales_invoice_item"],
				order_by="idx",
			):
				si_row = sold[row.sales_invoice_item]
				lines.append(
					frappe._dict(
						item_code=row.item_code,
						purchase_invoice=pi.name,
						pi_line=row.name,
						sales_invoice=sales_invoice,
						si_line=si_row.name,
						delivery_note=si_row.delivery_note,
						dn_line=si_row.dn_detail,
						left=flt(row.stock_qty) - returned_already("Purchase Invoice", row.name, doc.name),
					)
				)
	return lines


def allocate(wanted, lines, key):
	"""Spread quantities over received lines whose ``key`` matches. Returns (takes, what is left over)."""
	takes, over = [], {}
	for value, qty in wanted.items():
		for line in lines:
			if line[key] != value or flt(qty, 6) <= 0:
				continue
			take = min(flt(qty), max(line.left, 0))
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


# -- drafting ------------------------------------------------------------------


def draft(doc):
	"""The factory's return Delivery Note and the store's debit note, for the factory to count against."""
	if not doc.items:
		raise Hold(no_items())
	if not doc.store_order:
		raise Hold(_("The LithosPOS order it was returned from is not in ERPNext, or the return does not name it."))
	if frappe.db.get_value("Lithos Store Order", doc.store_order, "store") != doc.store:
		raise Hold(_("Store Order {0} is not an order of store {1}.").format(doc.store_order, doc.store))
	unmapped = [row.lithos_item_name or row.lithos_item_id for row in doc.items if not row.item_code]
	if unmapped:
		raise Hold(_("Not mapped to an ERPNext item: {0}. Map them in the Lithos Item Workbench.").format(", ".join(unmapped)))
	wanted = {}
	for row in doc.items:
		wanted[row.item_code] = wanted.get(row.item_code, 0) + flt(row.qty)
	if not any(flt(qty, 6) > 0 for qty in wanted.values()):
		raise Hold(_("The return has no quantities."))

	takes, over = allocate(wanted, received_lines(doc), "item_code")
	if over:
		raise Hold(
			_("More returned than the store received in ERPNext and has not sent back yet: {0}.").format(
				", ".join(f"{code} {qty:g}" for code, qty in over.items())
			)
		)
	if any(not line.dn_line for line, _qty in takes):
		raise Hold(_("The factory's invoice has no Delivery Note to return against. Make this return by hand."))

	warehouse = frappe.get_cached_doc("LithosPOS Settings").factory_warehouse
	for source, lines in by_document(takes, "delivery_note", "dn_line").items():
		note = make_return(doc, "Delivery Note", source, lines, warehouse)
		note.add_comment(
			"Comment",
			_("Returned by store {0} in LithosPOS ({1}). Count the goods, correct the quantities and submit.").format(
				doc.store, frappe.get_desk_link("Lithos Store Return", doc.name)
			),
		)
	for source, lines in by_document(takes, "purchase_invoice", "pi_line").items():
		make_return(doc, "Purchase Invoice", source, lines)
	doc.db_set({"status": WAITING, "message": None})
	tell_factory(doc)


def make_return(doc, doctype, source, lines, warehouse=None):
	"""A draft return of ``source`` with only ``lines`` ({original line: stock quantity}) on it."""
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
		if warehouse:
			row.warehouse = warehouse
		keep.append(row)
	if len(keep) != len(lines):
		frappe.throw(_("{0} has nothing left to return on some lines.").format(source))
	target.set("items", keep)
	target.set(LINK, doc.name)
	target.flags.ignore_permissions = True
	target.insert()
	return target


def tell_factory(doc):
	from al_qubaisi_modifications.lithos_store_orders import alert_recipients

	recipients = alert_recipients()
	if not recipients:
		return
	links = "".join(
		f"<li>{frappe.get_desk_link('Delivery Note', name)}</li>" for name in documents(doc.name, "Delivery Note", 0)
	)
	frappe.sendmail(
		recipients=recipients,
		subject=_("Store {0} is returning goods: {1}").format(doc.store, doc.return_no),
		message=_("Count the goods when they arrive, correct the quantities and submit:") + f"<ul>{links}</ul>",
		now=False,
	)


def delete_drafts(doc):
	frappe.flags.lithos_dropping_return = True
	try:
		for doctype in ("Delivery Note", "Sales Invoice", "Purchase Invoice"):
			for name in documents(doc.name, doctype, 0):
				frappe.delete_doc(doctype, name, ignore_permissions=True, force=True)
	finally:
		frappe.flags.lithos_dropping_return = False


def void(doc):
	submitted = [n for dt in ORIGINAL_LINE for n in documents(doc.name, dt, 1)]
	delete_drafts(doc)
	doc.status = VOIDED
	doc.message = (
		_("Voided in LithosPOS after these were submitted: {0}. Cancel them if the goods did not go back.").format(
			", ".join(submitted)
		)
		if submitted
		else _("Voided in LithosPOS; the drafts were deleted.")
	)


# -- the factory has counted ---------------------------------------------------


def settle(doc):
	"""Submit the factory's credit note and the store's debit note for what the factory counted."""
	counted, items = {}, {}
	for row in frappe.get_all(
		"Delivery Note Item",
		filters={"parent": ("in", documents(doc.name, "Delivery Note", 1))},
		fields=["dn_detail", "item_code", "stock_qty"],
	):
		counted[row.dn_detail] = counted.get(row.dn_detail, 0) + abs(flt(row.stock_qty))
		items[row.item_code] = items.get(row.item_code, 0) + abs(flt(row.stock_qty))
	takes, over = allocate(counted, received_lines(doc), "dn_line")
	if over:
		frappe.throw(
			_("The factory counted more than the store received and has not sent back yet. Cancel the return Delivery Note and correct it.")
		)

	for source, lines in by_document(takes, "sales_invoice", "si_line").items():
		make_return(doc, "Sales Invoice", source, lines).submit()

	drafts = {
		frappe.db.get_value("Purchase Invoice", name, "return_against"): name
		for name in documents(doc.name, "Purchase Invoice", 0)
	}
	for source, lines in by_document(takes, "purchase_invoice", "pi_line").items():
		debit = drafts.pop(source, None)
		debit = frappe.get_doc("Purchase Invoice", debit) if debit else None
		if debit and {row.purchase_invoice_item: abs(flt(row.stock_qty)) for row in debit.items} != lines:
			frappe.delete_doc("Purchase Invoice", debit.name, ignore_permissions=True, force=True)
			debit = None
		debit = debit or make_return(doc, "Purchase Invoice", source, lines)
		debit.flags.ignore_permissions = True
		debit.submit()
	for name in drafts.values():  # none of these came back
		frappe.delete_doc("Purchase Invoice", name, ignore_permissions=True, force=True)

	doc.reload()
	short = []
	for row in doc.items:
		row.counted_qty = min(flt(row.qty), items.get(row.item_code, 0))
		items[row.item_code] = items.get(row.item_code, 0) - row.counted_qty
		if flt(row.counted_qty, 3) < flt(row.qty, 3):
			short.append(f"{row.item_code} {row.counted_qty:g} / {flt(row.qty):g}")
	doc.status = RETURNED
	doc.message = (
		_("The factory counted less than LithosPOS shows returned: {0}. Correct the store's stock in LithosPOS.").format(
			"; ".join(short)
		)
		if short
		else None
	)
	doc.save(ignore_permissions=True)


def settle_job(name):
	if frappe.db.get_value("Lithos Store Return", name, "status") in (None, *FINAL):
		return
	from al_qubaisi_modifications.lithos_store_orders import LOCK
	from frappe.utils.synchronization import filelock

	with filelock(LOCK, timeout=600):  # the pull retries failed ones: never both at once
		safely(name, lambda: move_on(name))


# -- document events -----------------------------------------------------------


def delivery_note_on_submit(doc, method=None):
	if doc.get(LINK):
		frappe.enqueue(
			"al_qubaisi_modifications.lithos_store_returns.settle_job",
			queue="short",
			name=doc.get(LINK),
			enqueue_after_commit=True,
		)


def delivery_note_on_cancel(doc, method=None):
	set_failed(doc, _("Return {0} was cancelled. Cancel the credit note and debit note too, if they were submitted, then amend it or Try Again."))


def delivery_note_on_trash(doc, method=None):
	if not frappe.flags.lithos_dropping_return and doc.docstatus == 0:
		set_failed(doc, _("Draft return {0} was deleted. Try Again drafts a new one."))


def set_failed(note, message):
	name = note.get(LINK)
	if name and frappe.db.get_value("Lithos Store Return", name, "status") not in (None, VOIDED):
		frappe.db.set_value("Lithos Store Return", name, {"status": FAILED, "message": message.format(note.name)})
