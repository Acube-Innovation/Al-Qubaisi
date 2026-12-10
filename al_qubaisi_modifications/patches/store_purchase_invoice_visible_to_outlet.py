from frappe.custom.doctype.property_setter.property_setter import make_property_setter


def execute():
	# ERPNext before v15.128 checks a Purchase Invoice's represents_company (the factory) against
	# a store user's Company permission, so the outlet cannot see its own invoices. Newer ERPNext
	# ignores this field, as it already does on every other document of the supply.
	make_property_setter(
		"Purchase Invoice",
		"represents_company",
		"ignore_user_permissions",
		1,
		"Check",
		validate_fields_for_doctype=False,
	)
