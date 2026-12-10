# Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
# For license information, please see license.txt

"""Store orders to the factory, raised in LithosPOS and received in ERPNext.

1. A store raises a purchase order in LithosPOS to the factory's supplier. LithosPOS has no
   webhooks, so every minute this module asks for new ones (one call for every store), and every
   15 minutes it re-reads all open orders for changes. For each new order it drafts the store's
   own Purchase Order (outlet company, internal supplier = the factory) and a Sales Order in
   the factory (Al Qubaisi Group) to the outlet's internal customer, priced at cost
   (lithos_supply), the two linked as one inter-company order. One Lithos Store Order
   records each LithosPOS order and what became of it.
2. A factory user reviews the draft Sales Order and submits it by hand. Nothing here submits it.
   Submitting it brings the store's Purchase Order in line with it and submits that too, then
   tells the store (ERPNext alert and email), the factory's alert list (email) and LithosPOS
   (a note on the order).
3. The factory delivers and invoices as today. Submitting the Sales Invoice drafts the
   outlet's Purchase Invoice against the store's Purchase Order (lithos_supply).
4. The store counts what arrived and submits that Purchase Invoice, editing quantities first if
   less came; that brings the stock into the store's warehouse. Once every invoice of the order
   is confirmed, the received quantities are written onto the LithosPOS order and it is received
   there, which raises the store's stock in LithosPOS.

A store that receives the order in LithosPOS itself still works: the next pull submits its draft
Purchase Invoices with the quantities LithosPOS shows, and nothing is written back.
"""

import hashlib
import json

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, now_datetime, strip_html, today

from al_qubaisi_modifications.al_qubaisi_modifications.doctype.lithos_store_order.lithos_store_order import (
	order_name,
)
from al_qubaisi_modifications.lithos_adsr import LithosAPIError
from al_qubaisi_modifications.lithos_full import PURCH_RECEIVED, FullClient, normalise_item, normalise_order
from al_qubaisi_modifications.lithos_setup import INTER_COMPANY_PRICE_LIST

HELD = "Held"
SO_DRAFT = "Sales Order Draft"
SO_SUBMITTED = "Sales Order Submitted"
RECEIVED_IN_LITHOS = "Received in LithosPOS"
STOCK_RECEIVED = "Stock Received"
VOIDED = "Voided"
FAILED = "Failed"
FINAL = (STOCK_RECEIVED, VOIDED)

# Receipt in LithosPOS, once the store has confirmed it in ERPNext
RECEIPT_PENDING, RECEIPT_SENT, RECEIPT_FAILED, RECEIPT_NOT_NEEDED = "Pending", "Sent", "Failed", "Not Needed"

LIST_WINDOW_DAYS = 31  # orders dated within this many days are listed; older open ones are fetched by id
NEW_WINDOW_DAYS = 1  # the minute pull looks for new orders dated today or this many days back
JOB_ID = "lithos_store_orders"
NEW_JOB_ID = "lithos_store_orders_new"
LOCK = "lithos_store_orders"


# -- scheduling ----------------------------------------------------------------


def store_order_settings():
	settings = frappe.get_cached_doc("LithosPOS Settings")
	if not (settings.enabled and settings.store_orders_enabled):
		return None
	return settings


def sync_new_store_orders():
	"""Scheduler entry point (every minute): new orders only. LithosPOS has no webhooks yet."""
	if store_order_settings():
		frappe.enqueue(
			"al_qubaisi_modifications.lithos_store_orders.pull_new",
			queue="short",
			job_id=NEW_JOB_ID,
			deduplicate=True,
			timeout=300,
		)


def sync_store_orders():
	"""Scheduler entry point (every 15 minutes): every open order, changes, voids and receipts."""
	if store_order_settings():
		frappe.enqueue(
			"al_qubaisi_modifications.lithos_store_orders.pull_all",
			queue="long",
			job_id=JOB_ID,
			deduplicate=True,
			timeout=1800,
		)


@frappe.whitelist()
def pull_now():
	frappe.only_for(("System Manager", "Lithos Manager"))
	if not store_order_settings():
		frappe.throw(_("Turn on Pull Store Purchase Orders in LithosPOS Settings first."))
	frappe.enqueue(
		"al_qubaisi_modifications.lithos_store_orders.pull_all",
		queue="long",
		job_id=JOB_ID,
		deduplicate=True,
		timeout=1800,
	)
	return _("Pulling store orders from LithosPOS in the background.")


class Puller:
	"""One pull: a client, one item resolver per store, and the orders touched."""

	def __init__(self, settings, client=None):
		self.settings = settings
		self.client = client or FullClient(settings)
		self.merchant_id = str(settings.full_merchant_id or "").strip()
		self._resolvers = {}
		self._catalogue = {}
		self.created = []

	def resolver(self, store):
		from al_qubaisi_modifications.lithos import HOLD, ItemResolver

		if store not in self._resolvers:
			self._resolvers[store] = ItemResolver(self.settings, store, policy=HOLD)
		return self._resolvers[store]

	def catalogue(self, item_id, variant_id):
		key = (item_id, variant_id)
		if key not in self._catalogue:
			self._catalogue[key] = (
				normalise_item(self.client.item(item_id), variant_id) if item_id else ("", "", "")
			)
		return self._catalogue[key]


def stores_to_pull(settings, merchant_id):
	"""Stores set to pull factory orders, that sell through this merchant and post into an outlet company."""
	stores = []
	for store in frappe.get_all(
		"Lithos Store",
		filters={"store_orders": 1},
		fields=["name", "company", "branch", "warehouse", "lithos_company_id"],
		order_by="name",
	):
		if store.lithos_company_id and str(store.lithos_company_id).strip() != merchant_id:
			continue  # another LithosPOS merchant: the Full API token speaks for one only
		stores.append(store)
	return stores


def pull_new(client=None):
	"""New factory orders of every store, in one list call, so they reach the factory within a minute.

	Orders ERPNext already has are left to pull_all. Skipped while another pull is running."""
	settings = store_order_settings()
	if not settings:
		return
	from frappe.utils.file_lock import LockTimeoutError
	from frappe.utils.synchronization import filelock

	try:
		with filelock(LOCK, timeout=1):
			_pull_new(settings, client)
	except LockTimeoutError:
		return  # a pull is running; the next minute tries again


def _pull_new(settings, client):
	puller = Puller(settings, client)
	stores = {str(store.name): store for store in stores_to_pull(settings, puller.merchant_id)}
	if not stores:
		return
	to_date = getdate(today())
	from_date = max(getdate(settings.store_orders_from_date), add_days(to_date, -NEW_WINDOW_DAYS))
	try:
		raws = puller.client.purchase_orders(None, settings.factory_supplier_id, from_date, to_date)
	except LithosAPIError as e:
		frappe.log_error(title="LithosPOS new store orders", message=str(e))
		return
	for raw in raws:
		order = normalise_order(raw)
		store = stores.get(order.store_id)
		if not (store and order.id) or order.voided:
			continue
		if order.supplier_id and order.supplier_id != str(settings.factory_supplier_id).strip():
			continue
		if frappe.db.exists("Lithos Store Order", order_name(puller.merchant_id, order.id)):
			continue
		process_safely(puller, store, order)
	notify_new_drafts(settings, puller.created)


def pull_all(client=None):
	"""Pull every store's factory orders, then refresh the open ones the list did not cover."""
	settings = store_order_settings()
	if not settings:
		return
	from frappe.utils.synchronization import filelock

	# The minute pull must not draft an order this pull is drafting too.
	with filelock(LOCK, timeout=600):
		_pull_all(settings, client)


def _pull_all(settings, client):
	puller = Puller(settings, client)
	puller.client.token()  # sign in before any order is opened: a refresh commits
	seen = set()
	to_date = getdate(today())
	from_date = max(getdate(settings.store_orders_from_date), add_days(to_date, -LIST_WINDOW_DAYS))

	for store in stores_to_pull(settings, puller.merchant_id):
		try:
			raws = puller.client.purchase_orders(store.name, settings.factory_supplier_id, from_date, to_date)
		except LithosAPIError as e:
			frappe.log_error(title=f"LithosPOS store orders: store {store.name}", message=str(e))
			if e.permanent:
				break  # signed out, or the app lost its grant: no other store will work either
			continue
		for raw in raws:
			order = normalise_order(raw)
			if order.supplier_id and order.supplier_id != str(settings.factory_supplier_id).strip():
				continue
			if order.date and getdate(order.date) < getdate(settings.store_orders_from_date):
				continue
			seen.add(order.id)
			process_safely(puller, store, order)

	# Orders older than the list window that are still on their way.
	for row in frappe.get_all(
		"Lithos Store Order",
		filters={"status": ("not in", FINAL)},
		fields=["name", "lithos_po_id", "store"],
	):
		if row.lithos_po_id in seen:
			continue
		try:
			order = normalise_order(puller.client.purchase_order(row.lithos_po_id))
		except LithosAPIError as e:
			frappe.log_error(title=f"LithosPOS store order {row.name}", message=str(e))
			if e.permanent and e.status != 404:
				break
			continue
		store = frappe.get_doc("Lithos Store", row.store)
		process_safely(puller, store, order)

	# Receipts confirmed in ERPNext that LithosPOS has not taken yet.
	for name in frappe.get_all(
		"Lithos Store Order",
		filters={"lithos_receipt": ("in", (RECEIPT_PENDING, RECEIPT_FAILED))},
		pluck="name",
	):
		push_receipt_safely(name, puller.client)

	notify_new_drafts(settings, puller.created)


def process_safely(puller, store, order):
	"""Apply one order in its own transaction; a failure is recorded on it, never raised."""
	frappe.db.savepoint("lithos_store_order")
	try:
		apply_order(puller, store, order)
		frappe.db.commit()
	except Exception as e:
		try:
			frappe.db.rollback(save_point="lithos_store_order")
		except Exception:
			# A refresh token saved mid-order commits, which ends the savepoint.
			frappe.db.rollback()
		frappe.log_error(
			title=f"LithosPOS store order {order.id} (store {store.name})",
			message=frappe.get_traceback(with_context=True),
		)
		name = order_name(puller.merchant_id, order.id)
		values = {"status": FAILED, "message": strip_html(str(e))[:500], "last_pulled": now_datetime()}
		if frappe.db.exists("Lithos Store Order", name):
			frappe.db.set_value("Lithos Store Order", name, values)
		else:
			# A new order that failed must still show in the list, with why.
			failed = frappe.new_doc("Lithos Store Order")
			failed.flags.merchant_id = puller.merchant_id
			failed.update(
				{
					"lithos_po_id": order.id,
					"order_no": order.order_no or order.id,
					"store": store.name,
					"outlet_company": store.company,
					"order_date": getdate(order.date) if order.date else None,
					**values,
				}
			)
			failed.insert(ignore_permissions=True)
		frappe.db.commit()


def refresh_order(name):
	"""Pull one order by id and apply it, even one that is Failed. For the Pull Again button."""
	settings = store_order_settings()
	if not settings:
		frappe.throw(_("Turn on Pull Store Purchase Orders in LithosPOS Settings first."))
	doc = frappe.get_doc("Lithos Store Order", name)
	puller = Puller(settings)
	order = normalise_order(puller.client.purchase_order(doc.lithos_po_id))
	apply_order(puller, frappe.get_doc("Lithos Store", doc.store), order, manual=True)
	notify_new_drafts(settings, puller.created)
	return frappe.db.get_value("Lithos Store Order", name, "status")


# -- one order -----------------------------------------------------------------


def lines_hash(lines):
	key = [(line.item_id, line.variant_id, flt(line.qty, 6)) for line in lines or []]
	return hashlib.sha1(json.dumps(key).encode()).hexdigest()


def apply_order(puller, store, order, manual=False):
	"""Record the order as LithosPOS has it now, then move it on as far as it can go."""
	if not order.id:
		raise LithosAPIError(200, "unexpected_shape", _("A purchase order without an id."))
	if (
		not manual
		and frappe.db.get_value("Lithos Store Order", order_name(puller.merchant_id, order.id), "status")
		in FINAL
	):
		return None  # received or voided: nothing in LithosPOS can change it now
	if order.lines is None:
		# The list may leave the lines out; the order itself has them.
		order = normalise_order(puller.client.purchase_order(order.id))
		if order.lines is None:
			raise LithosAPIError(
				200, "unexpected_shape", _("Order {0} came back without lines.").format(order.id)
			)

	name = order_name(puller.merchant_id, order.id)
	exists = frappe.db.exists("Lithos Store Order", name)
	doc = frappe.get_doc("Lithos Store Order", name) if exists else frappe.new_doc("Lithos Store Order")
	doc.flags.merchant_id = puller.merchant_id
	received = order.purch_status == PURCH_RECEIVED and not order.voided

	doc.update(
		{
			"lithos_po_id": order.id,
			"order_no": order.order_no or order.id,
			"store": store.name,
			"outlet_company": store.company,
			"branch": store.branch,
			"order_date": getdate(order.date) if order.date else doc.order_date,
			"lithos_status": "Voided"
			if order.voided
			else {0: "Open", 1: "Partially Received", 2: "Received"}.get(order.purch_status, "Open"),
			"last_pulled": now_datetime(),
			"raw": json.dumps(order, indent=1, default=str),
		}
	)
	if received:
		doc.received_on = (
			getdate(order.recive_date) if order.recive_date else doc.received_on or getdate(today())
		)
		doc.supplier_invoice_no = order.invoice_no
	elif order.recive_date:
		doc.required_date = getdate(order.recive_date)

	new_hash = lines_hash(order.lines)
	lines_changed = new_hash != doc.lines_hash
	if lines_changed or received:
		set_lines(puller, doc, store, order, received)
		doc.lines_hash = new_hash

	if not exists:
		doc.insert(ignore_permissions=True)
	advance(puller, doc, store, order, lines_changed=lines_changed and exists, manual=manual)
	doc.save(ignore_permissions=True)
	if doc.lithos_receipt == RECEIPT_PENDING:
		push_receipt_safely(doc.name, puller.client)
	return doc


def set_lines(puller, doc, store, order, received):
	"""Order lines onto the record. Ordered qty is kept from before the receipt: receiving
	in LithosPOS overwrites the order's quantities with what arrived."""
	before = {(row.lithos_item_id, row.variant_id or ""): row for row in doc.items}
	rows = []
	for line in order.lines:
		old = before.pop((line.item_id, line.variant_id or ""), None)
		name, barcode, sku = line.item_name, line.barcode, line.sku
		if not (name and (barcode or sku)) and line.item_id:
			c_name, c_barcode, c_sku = puller.catalogue(line.item_id, line.variant_id)
			name, barcode, sku = name or c_name, barcode or c_barcode, sku or c_sku
		item_code = (old.item_code if old and old.item_code else None) or resolve_item(
			puller, store, name, barcode, sku
		)
		ordered = flt(old.qty) if (received and old) else flt(line.qty)
		rows.append(
			{
				"lithos_item_id": line.item_id,
				"line_id": line.line_id,
				"variant_id": line.variant_id,
				"lithos_item_name": name,
				"barcode": barcode,
				"lithos_sku": sku,
				"item_code": item_code,
				"qty": ordered,
				"received_qty": flt(line.qty) if received else 0,
				"rate": line.rate,
			}
		)
	if received:
		# A line taken off the order before receiving it: ordered, none arrived.
		for old in before.values():
			rows.append({**old.as_dict(), "received_qty": 0, "name": None, "idx": None})
	doc.set("items", rows)


def resolve_item(puller, store, name, barcode, sku):
	"""The ERPNext item for a LithosPOS line: SKU = item code, then the Lithos Item Map rules."""
	if sku and frappe.db.exists("Item", {"name": sku, "disabled": 0}):
		return sku
	if not (name or barcode):
		return None
	from al_qubaisi_modifications.lithos import MAPPED

	line = puller.resolver(store.name).resolve(barcode, name)
	return line.item_code if line.state == MAPPED else None


def advance(puller, doc, store, order, lines_changed=False, manual=False):
	"""Move the order to the next status its documents allow."""
	so = sales_order_state(doc.sales_order)

	if order.voided:
		void(doc, so)
		return

	if so and so.docstatus == 2:
		set_status(
			doc,
			FAILED,
			_("Sales Order {0} was cancelled in ERPNext. The order is still open in LithosPOS.").format(
				doc.sales_order
			),
		)
		return

	if doc.status == FAILED and not so and not manual:
		return  # someone deleted the draft: only Pull Again makes another

	if not so:
		create_sales_order(puller, doc, store)
		return

	if so.docstatus == 0:
		if lines_changed:
			update_sales_order(doc)
		if order.purch_status == PURCH_RECEIVED:
			set_status(
				doc,
				RECEIVED_IN_LITHOS,
				_("The store received this order in LithosPOS before the factory submitted {0}.").format(
					doc.sales_order
				),
			)
		else:
			set_status(doc, SO_DRAFT, None)
		return

	if lines_changed and order.purch_status != PURCH_RECEIVED:
		frappe.get_doc("Sales Order", doc.sales_order).add_comment(
			"Comment",
			_("The store changed its order in LithosPOS after this was submitted. Check the quantities."),
		)
	if order.purch_status == PURCH_RECEIVED:
		receive(doc)
	else:
		store_receipt(doc)  # the store confirms in ERPNext; Stock Received once all of it is


def set_status(doc, status, message):
	doc.status = status
	doc.message = message


def sales_order_state(name):
	if not name:
		return None
	return frappe.db.get_value(
		"Sales Order", name, ["name", "docstatus", "status", "per_billed", "per_delivered"], as_dict=True
	)


def void(doc, so):
	if so and so.docstatus == 0:
		frappe.flags.lithos_voiding_store_order = True
		try:
			delete_draft_purchase_order(doc)
			frappe.delete_doc("Sales Order", so.name, ignore_permissions=True, force=True)
		finally:
			frappe.flags.lithos_voiding_store_order = False
		doc.sales_order = None
		doc.purchase_order = None
		set_status(doc, VOIDED, _("Voided in LithosPOS; the draft Sales Order and Purchase Order were deleted."))
	elif so and so.docstatus == 1:
		if doc.status != VOIDED:
			frappe.get_doc("Sales Order", so.name).add_comment(
				"Comment",
				_("The store voided its LithosPOS order {0}. Close or cancel this order.").format(
					doc.order_no
				),
			)
		set_status(
			doc, VOIDED, _("Voided in LithosPOS after {0} was submitted: close or cancel it.").format(so.name)
		)
	else:
		delete_draft_purchase_order(doc)
		doc.purchase_order = None
		set_status(doc, VOIDED, None)


def delete_draft_purchase_order(doc):
	if doc.purchase_order and frappe.db.get_value("Purchase Order", doc.purchase_order, "docstatus") == 0:
		frappe.delete_doc("Purchase Order", doc.purchase_order, ignore_permissions=True, force=True)


# -- the factory's Sales Order -------------------------------------------------


def factory_customer(store, factory):
	"""The outlet company's internal customer in the factory, or a reason there is none."""
	from al_qubaisi_modifications.lithos_supply import outlet_company, supply_customer

	if store.company == factory:
		return None, _(
			"Store {0} posts into {1}, the factory itself: move its stock with a transfer."
		).format(store.name, factory)
	customer = supply_customer(store.branch, factory) if store.branch else None
	if not customer or outlet_company(customer, factory) != store.company:
		return None, _(
			"{0} has no internal customer in {1} allowed to transact with it. Set one up (Customer: Is Internal Customer, Represents Company {0})."
		).format(store.company, factory)
	return customer, None


def unusable_items(doc):
	"""Lines that cannot go on a Sales Order: unmapped, or not stock items."""
	problems = []
	for row in doc.items:
		if not row.item_code:
			problems.append(
				_("{0} is not mapped to an ERPNext item").format(row.lithos_item_name or row.lithos_item_id)
			)
		elif not frappe.get_cached_value("Item", row.item_code, "is_stock_item"):
			problems.append(_("{0} is not a stock item").format(row.item_code))
	return problems


def so_items(doc, warehouse, delivery_date):
	return [
		{
			"item_code": row.item_code,
			"qty": flt(row.qty),
			"uom": frappe.get_cached_value("Item", row.item_code, "stock_uom"),
			"conversion_factor": 1,
			"warehouse": warehouse,
			"delivery_date": delivery_date,
		}
		for row in doc.items
		if flt(row.qty) > 0
	]


def create_sales_order(puller, doc, store):
	settings = puller.settings
	problems = unusable_items(doc)
	if not doc.items:
		problems.append(_("the order has no lines"))
	if problems:
		set_status(
			doc,
			HELD,
			_("Held: {0}. Map items in the Lithos Item Workbench, then Pull Again.").format(
				"; ".join(problems)
			),
		)
		return
	customer, reason = factory_customer(store, settings.factory_company)
	if not customer:
		set_status(doc, HELD, reason)
		return
	supplier, reason = store_supplier(store, settings.factory_company)
	if not supplier:
		set_status(doc, HELD, reason)
		return

	delivery_date = max(getdate(doc.required_date or today()), getdate(today()))
	so = frappe.get_doc(
		{
			"doctype": "Sales Order",
			"company": settings.factory_company,
			"customer": customer,
			"transaction_date": today(),
			"delivery_date": delivery_date,
			"set_warehouse": settings.factory_warehouse,
			# ERPNext allows one Sales Order per customer PO number, and stores of one outlet
			# company share the customer: the store keeps two stores' order numbers apart.
			"po_no": f"{doc.order_no} · store {store.name}",
			"po_date": doc.order_date,
			"branch": store.branch,
			"custom_lithos_store_order": doc.name,
			"items": so_items(doc, settings.factory_warehouse, delivery_date),
		}
	)
	if store.branch:
		for item in so.items:
			item.branch = store.branch
	so.flags.ignore_permissions = True
	so.insert()
	so.add_comment(
		"Comment",
		_("Drafted from {0}'s LithosPOS order {1}. Check the quantities and submit.").format(
			store.name, frappe.get_desk_link("Lithos Store Order", doc.name)
		),
	)
	doc.sales_order = so.name
	doc.purchase_order = create_store_purchase_order(doc, store, so, supplier).name
	puller.created.append(so.name)
	set_status(doc, SO_DRAFT, None)


def update_sales_order(doc):
	"""The store changed its order before the factory submitted: redo the draft's lines."""
	if unusable_items(doc):
		set_status(
			doc, HELD, _("Held: the changed order has lines that cannot be supplied. Pull Again once mapped.")
		)
		return
	so = frappe.get_doc("Sales Order", doc.sales_order)
	warehouse = so.set_warehouse or frappe.get_cached_doc("LithosPOS Settings").factory_warehouse
	so.set("items", so_items(doc, warehouse, so.delivery_date))
	if so.get("branch"):
		for item in so.items:
			item.branch = so.branch
	so.flags.ignore_permissions = True
	so.save()
	so.add_comment("Comment", _("Lines updated: the store changed its order in LithosPOS."))
	if doc.purchase_order and frappe.db.get_value("Purchase Order", doc.purchase_order, "docstatus") == 0:
		po = frappe.get_doc("Purchase Order", doc.purchase_order)
		set_po_items(po, so, frappe.db.get_value("Lithos Store", doc.store, "cost_center"))
		po.flags.ignore_permissions = True
		po.save()


# -- the store's Purchase Order ------------------------------------------------


def store_supplier(store, factory):
	"""The factory's internal supplier in the outlet company, or a reason there is none."""
	if not store.warehouse:
		return None, _("Lithos Store {0} has no warehouse for the goods to arrive in.").format(store.name)
	# ERPNext takes the first enabled supplier that represents the factory as the inter-company one.
	supplier = frappe.db.get_value("Supplier", {"represents_company": factory, "disabled": 0})
	if not (
		supplier
		and frappe.db.get_value("Supplier", supplier, "is_internal_supplier")
		and frappe.db.exists(
			"Allowed To Transact With", {"parent": supplier, "parenttype": "Supplier", "company": store.company}
		)
	):
		return None, _(
			"{0} has no internal supplier for {1}. Set one up (Supplier: Is Internal Supplier, Represents Company {1}, Allowed To Transact With {0})."
		).format(store.company, factory)
	return supplier, None


def set_po_items(po, so, cost_center=None):
	"""The store's order lines as the factory has them: same items, quantities and rates."""
	po.set(
		"items",
		[
			{
				"item_code": row.item_code,
				"qty": row.qty,
				"uom": row.uom,
				"conversion_factor": row.conversion_factor,
				"rate": row.rate,
				"schedule_date": max(getdate(row.delivery_date or so.delivery_date), getdate(po.transaction_date)),
				"warehouse": po.set_warehouse,
				"cost_center": cost_center,
				"branch": so.get("branch"),
			}
			for row in so.items
		],
	)
	po.schedule_date = min(row.schedule_date for row in po.items) if po.items else po.schedule_date


def create_store_purchase_order(doc, store, so, supplier):
	"""The store's draft Purchase Order, linked to the factory's draft Sales Order."""
	po = frappe.new_doc("Purchase Order")
	po.update(
		{
			"company": store.company,
			"supplier": supplier,
			"transaction_date": today(),
			"schedule_date": so.delivery_date,
			"set_warehouse": store.warehouse,
			"inter_company_order_reference": so.name,
			"ignore_pricing_rule": 1,
			"remarks": _("LithosPOS order {0} of store {1}, supplied by {2} on {3}.").format(
				doc.order_no, store.name, so.company, so.name
			),
		}
	)
	if frappe.db.exists("Price List", INTER_COMPANY_PRICE_LIST):
		po.buying_price_list = INTER_COMPANY_PRICE_LIST
	if po.meta.has_field("branch"):
		po.branch = store.branch
	set_po_items(po, so, frappe.db.get_value("Lithos Store", store.name, "cost_center"))
	po.flags.ignore_permissions = True
	po.insert()
	po.add_comment(
		"Comment",
		_("Drafted from {0}'s LithosPOS order {1}. It is submitted when {2} submits {3}.").format(
			store.name, frappe.get_desk_link("Lithos Store Order", doc.name), so.company, so.name
		),
	)
	return po


# -- receiving -----------------------------------------------------------------


def invoices_of(sales_order):
	"""Submitted Sales Invoices that bill this order, and the outlet Purchase Invoices for each."""
	sales_invoices = frappe.get_all(
		"Sales Invoice Item",
		filters={"sales_order": sales_order, "docstatus": 1},
		pluck="parent",
		distinct=True,
	)
	sales_invoices = [
		name for name in sales_invoices if not frappe.db.get_value("Sales Invoice", name, "is_return")
	]
	purchase = {
		name: frappe.get_all(
			"Purchase Invoice",
			filters={"inter_company_invoice_reference": name, "docstatus": ("<", 2)},
			fields=["name", "docstatus", "creation"],
			order_by="creation",
		)
		for name in sales_invoices
	}
	return sales_invoices, purchase


def receive(doc):
	"""The store received the order in LithosPOS: submit its Purchase Invoices for what arrived."""
	so = sales_order_state(doc.sales_order)
	if so.status not in ("Completed", "Closed") and flt(so.per_billed) < 99.99:
		set_status(
			doc,
			RECEIVED_IN_LITHOS,
			_(
				"Received in LithosPOS. Waiting for the factory to deliver and invoice {0} ({1}% billed)."
			).format(so.name, flt(so.per_billed, 1)),
		)
		return

	sales_invoices, purchase = invoices_of(so.name)
	missing = [si for si, pis in purchase.items() if not pis]
	if missing or not sales_invoices:
		set_status(
			doc,
			RECEIVED_IN_LITHOS,
			_(
				"Received in LithosPOS, but these invoices have no outlet Purchase Invoice: {0}. Use Create > Purchase Invoice on them."
			).format(", ".join(missing) or _("no invoice yet")),
		)
		return

	all_pis = [pi for pis in purchase.values() for pi in pis]
	pool = {}
	for row in doc.items:
		if row.item_code:
			pool[row.item_code] = pool.get(row.item_code, 0) + flt(row.received_qty)
	# What the outlet already confirmed by hand counts against what LithosPOS says arrived.
	for pi in all_pis:
		if pi.docstatus == 1:
			for item_code, qty in frappe.get_all(
				"Purchase Invoice Item",
				filters={"parent": pi.name},
				fields=["item_code", "stock_qty"],
				as_list=True,
			):
				pool[item_code] = pool.get(item_code, 0) - flt(qty)

	notes = []
	frappe.flags.lithos_receiving = True  # purchase_invoice_on_submit: LithosPOS already has these
	try:
		submit_received(doc, all_pis, pool, notes)
	finally:
		frappe.flags.lithos_receiving = False

	extra = [f"{code} {flt(qty, 3)}" for code, qty in pool.items() if flt(qty, 3) > 0]
	if extra:
		notes.append(_("LithosPOS shows more received than invoiced: {0}").format(", ".join(extra)))

	doc.purchase_invoices = "\n".join(pi.name for pi in all_pis)
	doc.lithos_receipt = RECEIPT_NOT_NEEDED
	doc.lithos_receipt_message = _("Received by the store in LithosPOS.")
	set_status(doc, STOCK_RECEIVED, "; ".join(notes) or None)
	close_store_purchase_order(doc)


def submit_received(doc, all_pis, pool, notes):
	"""Submit each draft Purchase Invoice with what LithosPOS says arrived of it."""
	for pi in all_pis:
		if pi.docstatus != 0:
			continue
		doc_pi = frappe.get_doc("Purchase Invoice", pi.name)
		keep = []
		for row in doc_pi.items:
			take = min(flt(row.stock_qty), max(pool.get(row.item_code, 0), 0))
			pool[row.item_code] = pool.get(row.item_code, 0) - take
			if take > 0:
				row.qty = flt(take / flt(row.conversion_factor or 1), row.precision("qty"))
				# A buying line must have received = accepted + rejected.
				row.received_qty = row.qty
				row.rejected_qty = 0
				keep.append(row)
		if not keep:
			notes.append(_("{0}: nothing on it arrived, left as a draft").format(pi.name))
			continue
		doc_pi.set("items", keep)
		doc_pi.flags.ignore_permissions = True
		doc_pi.save()
		doc_pi.submit()
		doc_pi.add_comment(
			"Comment",
			_("Submitted with the quantities the store received in LithosPOS ({0}).").format(
				frappe.get_desk_link("Lithos Store Order", doc.name)
			),
		)


# -- document events -----------------------------------------------------------


def order_of(sales_order):
	name = sales_order.get("custom_lithos_store_order")
	if name and frappe.db.exists("Lithos Store Order", name):
		return frappe.get_doc("Lithos Store Order", name)
	return None


def sales_order_on_submit(doc, method=None):
	order = order_of(doc)
	if not order:
		return
	frappe.enqueue(
		"al_qubaisi_modifications.lithos_store_orders.confirm_job",
		queue="short",
		name=order.name,
		enqueue_after_commit=True,
	)
	if order.lithos_status == "Received":
		# Received before the factory submitted: finish once the invoices exist.
		enqueue_receive(order.name)
		return
	order.db_set({"status": SO_SUBMITTED, "message": None})


def sales_order_on_cancel(doc, method=None):
	order = order_of(doc)
	if order:
		cancel_store_purchase_order(order, doc)
	if order and order.status != VOIDED:
		order.db_set(
			{
				"status": FAILED,
				"message": _(
					"Sales Order {0} was cancelled in ERPNext. The order is still open in LithosPOS."
				).format(doc.name),
			}
		)


def sales_order_on_trash(doc, method=None):
	if frappe.flags.lithos_voiding_store_order:
		return
	order = order_of(doc)
	if order:
		# The draft Purchase Order links to this Sales Order: it goes first, or the delete is refused.
		delete_draft_purchase_order(order)
	if order and order.status != VOIDED:
		order.db_set(
			{
				"sales_order": None,
				"purchase_order": None,
				"status": FAILED,
				"message": _("The draft Sales Order {0} was deleted. Pull Again to draft a new one.").format(
					doc.name
				),
			}
		)


def cancel_store_purchase_order(order, so):
	"""The factory cancelled: the store's order goes too, unless something was received or billed on it."""
	if not order.purchase_order:
		return
	po = frappe.db.get_value(
		"Purchase Order", order.purchase_order, ["docstatus", "per_received", "per_billed"], as_dict=True
	)
	if not po or po.docstatus != 1:
		return
	doc = frappe.get_doc("Purchase Order", order.purchase_order)
	if flt(po.per_received) or flt(po.per_billed):
		doc.add_comment(
			"Comment", _("{0} cancelled {1}. Close this order once the store has settled it.").format(so.company, so.name)
		)
		return
	doc.flags.ignore_permissions = True
	doc.cancel()
	doc.add_comment("Comment", _("Cancelled with {0}'s Sales Order {1}.").format(so.company, so.name))


def sales_invoice_on_submit(doc, method=None):
	"""After the outlet's Purchase Invoice is drafted: an order already received can be finished,
	and any other store order's Purchase Invoice is submitted with the factory's invoice."""
	submit = False
	for sales_order in {row.sales_order for row in doc.items if row.sales_order}:
		name = frappe.db.get_value("Sales Order", sales_order, "custom_lithos_store_order")
		if not name:
			continue
		if frappe.db.get_value("Lithos Store Order", name, "status") == RECEIVED_IN_LITHOS:
			enqueue_receive(name)
		else:
			submit = True
	if submit and not doc.is_return:
		submit_store_invoices(doc)


def submit_store_invoices(invoice):
	"""The store only orders in LithosPOS: what the factory invoices, the store receives.

	Its Purchase Invoice on_submit then receives the order in LithosPOS. A failure never stops
	the factory's invoice: the draft stays for the store to submit."""
	submitter = frappe.session.user
	for name in frappe.get_all(
		"Purchase Invoice",
		filters={"inter_company_invoice_reference": invoice.name, "docstatus": 0},
		pluck="name",
	):
		frappe.db.savepoint("lithos_store_pi")
		frappe.set_user("Administrator")  # the factory user may see nothing of the outlet company
		try:
			pi = frappe.get_doc("Purchase Invoice", name)
			pi.submit()
			pi.add_comment("Comment", _("Submitted when {0} submitted {1}.").format(submitter, invoice.name))
		except Exception as e:
			frappe.db.rollback(save_point="lithos_store_pi")
			frappe.log_error(
				title=f"Store Purchase Invoice not submitted ({name})",
				message=frappe.get_traceback(with_context=True),
				reference_doctype="Purchase Invoice",
				reference_name=name,
			)
			invoice.add_comment(
				"Comment",
				_("The store's Purchase Invoice {0} was left as a draft: {1}").format(
					frappe.get_desk_link("Purchase Invoice", name), strip_html(str(e))[:300]
				),
			)
		finally:
			frappe.set_user(submitter)


def enqueue_receive(name):
	frappe.enqueue(
		"al_qubaisi_modifications.lithos_store_orders.receive_job",
		queue="short",
		name=name,
		enqueue_after_commit=True,
	)


def receive_job(name):
	if not frappe.db.exists("Lithos Store Order", name):
		return
	doc = frappe.get_doc("Lithos Store Order", name)
	if doc.status in FINAL or doc.lithos_status != "Received" or not doc.sales_order:
		return
	so = sales_order_state(doc.sales_order)
	if not so or so.docstatus != 1:
		return
	receive(doc)
	doc.save(ignore_permissions=True)


# -- telling the factory -------------------------------------------------------


def notify_new_drafts(settings, sales_orders):
	recipients = [
		r.strip() for r in (settings.alert_recipients or "").replace(",", "\n").split("\n") if r.strip()
	]
	if not (sales_orders and recipients):
		return
	links = "".join(f"<li>{frappe.get_desk_link('Sales Order', name)}</li>" for name in sales_orders)
	frappe.sendmail(
		recipients=recipients,
		subject=_("{0} new store order(s) to review").format(len(sales_orders)),
		message=_("Stores ordered from the factory in LithosPOS. Review and submit:") + f"<ul>{links}</ul>",
		now=False,
	)


# -- the factory confirms ------------------------------------------------------


def confirm_job(name):
	"""After the factory submits the Sales Order: submit the store's Purchase Order, then tell everyone.

	Each step stands alone: one failing is logged on the order and never undoes the others."""
	if not frappe.db.exists("Lithos Store Order", name):
		return
	doc = frappe.get_doc("Lithos Store Order", name)
	if not doc.sales_order or frappe.db.get_value("Sales Order", doc.sales_order, "docstatus") != 1:
		return
	so = frappe.get_doc("Sales Order", doc.sales_order)
	store = frappe.get_doc("Lithos Store", doc.store)
	problems = []

	frappe.db.savepoint("lithos_confirm")
	try:
		po = submit_store_purchase_order(doc, store, so)
		doc.db_set({"purchase_order": po.name, "factory_confirmed_on": now_datetime()})
		frappe.db.commit()
	except Exception as e:
		frappe.db.rollback(save_point="lithos_confirm")
		po = None
		problems.append(_("the store's Purchase Order was not submitted: {0}").format(strip_html(str(e))[:300]))
		frappe.log_error(
			title=f"Store Purchase Order for {so.name}",
			message=frappe.get_traceback(with_context=True),
			reference_doctype="Lithos Store Order",
			reference_name=doc.name,
		)

	for step, label in (
		(lambda: notify_store_users(doc, store, so, po), _("store users not notified")),
		(lambda: notify_factory_list(doc, so), _("factory alert list not emailed")),
		(lambda: note_confirmation_in_lithos(doc, so), _("note not written to LithosPOS")),
	):
		try:
			step()
		except Exception as e:
			problems.append(f"{label}: {strip_html(str(e))[:200]}")
			frappe.log_error(
				title=f"Store order {doc.name}: {label}",
				message=frappe.get_traceback(with_context=True),
				reference_doctype="Lithos Store Order",
				reference_name=doc.name,
			)
	if problems:
		doc.db_set("message", _("Confirmed by the factory, but {0}.").format("; ".join(problems)))
	frappe.db.commit()


def submit_store_purchase_order(doc, store, so):
	"""The store's Purchase Order as the factory confirmed it, submitted. Made now if the pull made none."""
	if doc.purchase_order and frappe.db.exists("Purchase Order", doc.purchase_order):
		po = frappe.get_doc("Purchase Order", doc.purchase_order)
		if po.docstatus == 1:
			return po
		if po.docstatus == 2:
			po = None
	else:
		po = None
	if not po:
		supplier, reason = store_supplier(store, so.company)
		if not supplier:
			frappe.throw(reason)
		po = create_store_purchase_order(doc, store, so, supplier)
	set_po_items(po, so, store.cost_center)
	po.inter_company_order_reference = so.name
	po.flags.ignore_permissions = True
	po.save()
	po.submit()
	po.add_comment("Comment", _("Submitted: {0} confirmed {1}.").format(so.company, so.name))
	return po


def lines_summary(so):
	return "".join(
		f"<tr><td>{frappe.utils.escape_html(row.item_name or row.item_code)}</td>"
		f"<td style='text-align:right'>{flt(row.qty, 3):g} {row.uom}</td></tr>"
		for row in so.items
	)


def store_users(store):
	"""Enabled users limited to the store's company or branch by a User Permission."""
	users = set()
	for allow, value in (("Company", store.company), ("Branch", store.branch)):
		if value:
			users.update(
				frappe.get_all("User Permission", filters={"allow": allow, "for_value": value}, pluck="user")
			)
	users -= {"Administrator", "Guest"}
	return sorted(u for u in users if frappe.db.get_value("User", u, "enabled"))


def notify_store_users(doc, store, so, po):
	users = store_users(store)
	if not users:
		return
	subject = _("Order {0} confirmed by the factory").format(doc.order_no)
	link = frappe.get_desk_link("Purchase Order", po.name) if po else frappe.get_desk_link("Lithos Store Order", doc.name)
	message = _("{0} confirmed your LithosPOS order {1} as {2}, due {3}. Your Purchase Order: {4}.").format(
		so.company, doc.order_no, so.name, frappe.format(so.delivery_date, "Date"), link
	)
	body = (
		f"<p>{message}</p><table cellpadding=4>{lines_summary(so)}</table>"
		f"<p>{_('When the goods arrive, count them and submit the Purchase Invoice the factory sends.')}</p>"
	)
	from frappe.desk.doctype.notification_log.notification_log import enqueue_create_notification

	enqueue_create_notification(
		users,
		{
			"type": "Alert",
			"document_type": "Purchase Order" if po else "Lithos Store Order",
			"document_name": po.name if po else doc.name,
			"subject": subject,
			"email_content": body,
			"from_user": frappe.session.user,
		},
	)
	emails = [frappe.db.get_value("User", u, "email") for u in users]
	frappe.sendmail(recipients=[e for e in emails if e], subject=subject, message=body, now=False)


def alert_recipients(settings=None):
	settings = settings or frappe.get_cached_doc("LithosPOS Settings")
	return [r.strip() for r in (settings.alert_recipients or "").replace(",", "\n").split("\n") if r.strip()]


def notify_factory_list(doc, so):
	recipients = alert_recipients()
	if not recipients:
		return
	frappe.sendmail(
		recipients=recipients,
		subject=_("Store order {0} confirmed: {1}").format(doc.order_no, so.name),
		message=_("{0} submitted {1} for store {2} ({3}), due {4}.").format(
			frappe.session.user,
			frappe.get_desk_link("Sales Order", so.name),
			doc.store,
			doc.outlet_company,
			frappe.format(so.delivery_date, "Date"),
		)
		+ f"<table cellpadding=4>{lines_summary(so)}</table>",
		now=False,
	)


def note_confirmation_in_lithos(doc, so, client=None):
	"""Add 'Confirmed by the factory' to the LithosPOS order's narration, once."""
	settings = store_order_settings()
	if not settings:
		return
	client = client or FullClient(settings)
	order = normalise_order(client.purchase_order(doc.lithos_po_id))
	if order.voided or order.purch_status == PURCH_RECEIVED or so.name in (order.narration or ""):
		return
	note = _("Confirmed by factory: {0}, due {1}").format(so.name, so.delivery_date)
	narration = f"{order.narration} | {note}" if order.narration else note
	client.update_purchase_order(doc.lithos_po_id, {"narration": narration[:500]})


# -- the store receives in ERPNext ---------------------------------------------


def purchase_invoice_on_submit(doc, method=None):
	"""The store confirmed a Purchase Invoice from the factory: see whether its order is complete."""
	if frappe.flags.lithos_receiving or not doc.inter_company_invoice_reference:
		return  # receive() is submitting it, from LithosPOS's quantities
	for sales_order in set(
		frappe.get_all(
			"Sales Invoice Item",
			filters={"parent": doc.inter_company_invoice_reference, "sales_order": ("is", "set")},
			pluck="sales_order",
		)
	):
		name = frappe.db.get_value("Sales Order", sales_order, "custom_lithos_store_order")
		if name and frappe.db.exists("Lithos Store Order", name):
			frappe.enqueue(
				"al_qubaisi_modifications.lithos_store_orders.store_receipt_job",
				queue="short",
				name=name,
				enqueue_after_commit=True,
			)


def store_receipt_job(name):
	if not frappe.db.exists("Lithos Store Order", name):
		return
	doc = frappe.get_doc("Lithos Store Order", name)
	if doc.status in FINAL or doc.lithos_status == "Received":
		return
	store_receipt(doc)
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	if doc.lithos_receipt == RECEIPT_PENDING:
		push_receipt_safely(doc.name)


def store_receipt(doc):
	"""Stock Received once the factory has invoiced everything and the store confirmed every invoice."""
	so = sales_order_state(doc.sales_order)
	if not so or so.docstatus != 1:
		return
	sales_invoices, purchase = invoices_of(so.name)
	if not sales_invoices:
		set_status(doc, SO_SUBMITTED, None)
		return
	drafts = [pi.name for pis in purchase.values() for pi in pis if pi.docstatus == 0]
	missing = [si for si, pis in purchase.items() if not pis]
	billed = so.status in ("Completed", "Closed") or flt(so.per_billed) >= 99.99
	if drafts or missing or not billed:
		waiting = []
		if drafts:
			waiting.append(_("the store to submit {0}").format(", ".join(drafts)))
		if missing:
			waiting.append(_("an outlet Purchase Invoice for {0} (Create > Purchase Invoice)").format(", ".join(missing)))
		if not billed:
			waiting.append(_("the factory to invoice the rest of {0} ({1}% billed)").format(so.name, flt(so.per_billed, 1)))
		set_status(doc, SO_SUBMITTED, _("Waiting for {0}.").format("; ".join(waiting)))
		return

	received = {}
	for pis in purchase.values():
		for pi in pis:
			for item_code, qty in frappe.get_all(
				"Purchase Invoice Item", filters={"parent": pi.name}, fields=["item_code", "stock_qty"], as_list=True
			):
				received[item_code] = received.get(item_code, 0) + flt(qty)
	for row in doc.items:
		take = min(flt(row.qty), received.get(row.item_code, 0)) if row.item_code else 0
		row.received_qty = take
		if row.item_code:
			received[row.item_code] -= take
	# More arrived than ordered on a line: it goes on the first line of that item.
	for row in doc.items:
		if row.item_code and flt(received.get(row.item_code), 6) > 0:
			row.received_qty = flt(row.received_qty) + received.pop(row.item_code)

	doc.received_on = getdate(today())
	doc.supplier_invoice_no = ", ".join(sales_invoices)[:140]
	doc.purchase_invoices = "\n".join(pi.name for pis in purchase.values() for pi in pis)
	doc.lithos_receipt = RECEIPT_PENDING
	doc.lithos_receipt_message = None
	set_status(doc, STOCK_RECEIVED, None)
	close_store_purchase_order(doc)


def close_store_purchase_order(doc):
	"""What the store did not receive will not come: close the rest of its Purchase Order."""
	if not doc.purchase_order:
		return
	po = frappe.db.get_value("Purchase Order", doc.purchase_order, ["docstatus", "status", "per_received"], as_dict=True)
	if po and po.docstatus == 1 and po.status not in ("Closed", "Completed") and flt(po.per_received) < 99.99:
		order = frappe.get_doc("Purchase Order", doc.purchase_order)
		order.flags.ignore_permissions = True
		order.update_status("Closed")
		order.add_comment("Comment", _("Closed: the store has confirmed everything the factory invoiced."))


# -- writing the receipt back to LithosPOS -------------------------------------


def receipt_lines(doc, order):
	"""The LithosPOS order's lines, with the quantities the store confirmed in ERPNext.

	PATCH replaces the order's lines, so every line is sent, with its id; one that nothing
	arrived for is sent with qty 0 rather than left out, which would delete it."""
	by_line = {row.line_id: row for row in doc.items if row.line_id}
	by_item = {(row.lithos_item_id, row.variant_id or ""): row for row in doc.items}
	lines = []
	for line in order.lines or []:
		row = by_line.get(line.line_id) or by_item.get((line.item_id, line.variant_id or ""))
		qty = flt(row.received_qty) if row else 0
		rate = flt(line.rate)
		lines.append(
			{
				"id": cint(line.line_id) if str(line.line_id).isdigit() else line.line_id,
				"itemId": cint(line.item_id),
				"variantId": cint(line.variant_id),
				"qty": qty,
				"rate": rate,
				"taxableAmount": flt(qty * rate, 2),
			}
		)
	return lines


def push_receipt(doc, client=None):
	"""Put the received quantities on the LithosPOS order and receive it. Sets lithos_receipt."""
	settings = store_order_settings()
	if not settings:
		doc.lithos_receipt = RECEIPT_FAILED
		doc.lithos_receipt_message = _("Store orders are switched off in LithosPOS Settings.")
		return
	client = client or FullClient(settings)
	order = normalise_order(client.purchase_order(doc.lithos_po_id))
	if order.voided:
		doc.lithos_receipt, doc.lithos_receipt_message = RECEIPT_NOT_NEEDED, _("Voided in LithosPOS.")
		return
	if order.purch_status == PURCH_RECEIVED:
		# Received there already: by the store, or by an earlier attempt whose reply was lost.
		doc.lithos_receipt = RECEIPT_SENT
		doc.lithos_receipt_message = _("LithosPOS already shows the order received.")
		return
	if order.lines is None:
		raise LithosAPIError(200, "unexpected_shape", _("Order {0} came back without lines.").format(order.id))
	client.update_purchase_order(doc.lithos_po_id, {"items": receipt_lines(doc, order)})
	client.receive_purchase_order(
		doc.lithos_po_id, doc.supplier_invoice_no or doc.sales_order, doc.received_on or today()
	)
	doc.lithos_receipt = RECEIPT_SENT
	doc.lithos_receipt_message = None
	frappe.get_doc("Lithos Store Order", doc.name).add_comment(
		"Comment", _("Received in LithosPOS with the quantities confirmed in ERPNext.")
	)


def push_receipt_safely(name, client=None):
	"""One attempt; a failure is kept on the order for the next pull to retry."""
	doc = frappe.get_doc("Lithos Store Order", name)
	try:
		push_receipt(doc, client)
	except Exception as e:
		doc.lithos_receipt = RECEIPT_FAILED
		doc.lithos_receipt_message = strip_html(str(e))[:500]
		frappe.log_error(
			title=f"LithosPOS receipt for {name}",
			message=frappe.get_traceback(with_context=True),
			reference_doctype="Lithos Store Order",
			reference_name=name,
		)
	doc.db_set({"lithos_receipt": doc.lithos_receipt, "lithos_receipt_message": doc.lithos_receipt_message})
	frappe.db.commit()
	return doc.lithos_receipt


def link_store_purchase_order(pi, invoice):
	"""Point the outlet's Purchase Invoice lines at the store's Purchase Order, so it shows received.

	A line is linked only when its rate is the order's: Buying Settings keeps one rate through the
	purchase cycle, and the factory invoices at what the delivery cost, which can differ from the
	cost when it confirmed. Returns the items that could not be linked."""
	orders = set()
	for row in invoice.items:
		if row.sales_order:
			po = frappe.db.get_value("Lithos Store Order", {"sales_order": row.sales_order}, "purchase_order")
			if po and frappe.db.get_value("Purchase Order", po, ["docstatus", "company"]) == (1, pi.company):
				orders.add(po)
	if not orders:
		return []
	lines = frappe.get_all(
		"Purchase Order Item",
		filters={"parent": ("in", list(orders))},
		fields=["name", "parent", "item_code", "stock_qty", "received_qty", "conversion_factor", "rate"],
		order_by="parent, idx",
	)
	pending = {line.name: flt(line.stock_qty) - flt(line.received_qty) * flt(line.conversion_factor or 1) for line in lines}
	unlinked = []
	for item in pi.items:
		qty = flt(item.qty) * flt(item.conversion_factor or 1)
		for line in lines:
			if line.item_code != item.item_code or pending[line.name] + 1e-6 < qty:
				continue
			if flt(line.rate, item.precision("rate")) != flt(item.rate, item.precision("rate")):
				continue
			item.purchase_order, item.po_detail = line.parent, line.name
			pending[line.name] -= qty
			break
		else:
			unlinked.append(item.item_code)
	return unlinked
