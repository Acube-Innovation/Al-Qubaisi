# Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


def order_name(merchant_id, po_id):
	"""One record per LithosPOS purchase order, so every pull updates the same one."""
	return f"LSO-{merchant_id}-{po_id}"


class LithosStoreOrder(Document):
	def autoname(self):
		self.name = order_name(self.flags.merchant_id or "0", self.lithos_po_id)


@frappe.whitelist()
def pull_now(name: str):
	"""Pull this one order from LithosPOS again and move it on as far as it can go."""
	from al_qubaisi_modifications.lithos_store_orders import refresh_order

	frappe.only_for(("System Manager", "Lithos Manager"))
	return refresh_order(name)


@frappe.whitelist()
def send_receipt(name: str):
	"""Try again now to receive this order in LithosPOS with the quantities confirmed in ERPNext."""
	from al_qubaisi_modifications.lithos_store_orders import push_receipt_safely

	frappe.only_for(("System Manager", "Lithos Manager"))
	return push_receipt_safely(name)
