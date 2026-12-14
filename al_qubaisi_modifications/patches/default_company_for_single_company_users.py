import frappe


def execute():
	# A user kept to one company but with no default gets the global default company in report
	# filters (Trial Balance, Balance Sheet), which they cannot see, so those reports show nothing.
	for user in frappe.db.sql_list(
		"""select user from `tabUser Permission` where allow = 'Company'
		group by user having count(*) = 1 and max(is_default) = 0"""
	):
		frappe.db.set_value("User Permission", {"user": user, "allow": "Company"}, "is_default", 1)
		frappe.cache.hdel("user_permissions", user)
