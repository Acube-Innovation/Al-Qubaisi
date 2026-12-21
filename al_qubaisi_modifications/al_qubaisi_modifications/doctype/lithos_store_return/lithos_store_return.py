# Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


def return_name(merchant_id, return_id):
	"""One record per LithosPOS purchase return, so every pull updates the same one."""
	return f"LSR-{merchant_id}-{return_id}"


class LithosStoreReturn(Document):
	def autoname(self):
		self.name = return_name(self.flags.merchant_id or "0", self.lithos_return_id)


@frappe.whitelist()
def try_again(name: str):
	"""Move this return on as far as it can go, after whatever held it has been fixed."""
	from al_qubaisi_modifications.lithos_store_returns import retry

	frappe.only_for(("System Manager", "Lithos Manager"))
	return retry(name)
