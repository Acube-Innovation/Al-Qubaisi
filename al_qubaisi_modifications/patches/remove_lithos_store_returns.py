import frappe


def execute():
	"""Returns are no longer read from LithosPOS: it does not send their items.

	Migrate removes the Lithos Store Return DocTypes but not the links to them, which would then
	point at nothing. The tables and columns stay, so no recorded return is lost."""
	for doctype in ("Delivery Note", "Sales Invoice", "Purchase Invoice"):
		name = f"{doctype}-custom_lithos_store_return"
		if frappe.db.exists("Custom Field", name):
			frappe.delete_doc("Custom Field", name, force=True)
