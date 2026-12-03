"""Move LithosPOS Settings from the legacy openApi feed to the ADSR API v1.

The legacy key and key id cannot authenticate against ADSR v1, so they are cleared and the
integration is switched off until an ADSR key and Company ID are entered. Otherwise every
nightly run would fail. Safe to run more than once.
"""

import frappe

SETTINGS = "LithosPOS Settings"
OLD_BASE_MARKER = "/openApi/"
NEW_BASE = "https://api.lithospos.com/v1"
NEW_DEFAULTS = {"requests_per_minute": 240, "reconciliation_tolerance": 0.05}
OLD_LOOK_BACK_DEFAULTS = (None, "", "0", "3")


def execute():
	stored = dict(frappe.db.sql("select field, value from `tabSingles` where doctype = %s", SETTINGS))
	base = stored.get("base_url") or ""
	if not base or OLD_BASE_MARKER in base:
		frappe.db.set_single_value(SETTINGS, "base_url", NEW_BASE)

	# Password fields live in __Auth keyed by (doctype, name, fieldname); a Single's name is its doctype.
	# (frappe.db.exists would look in `tab__Auth`, so ask the table directly.)
	legacy_key_present = frappe.db.sql(
		"select 1 from `__Auth` where doctype = %s and name = %s and fieldname = 'api_keyid'",
		(SETTINGS, SETTINGS),
	)
	if legacy_key_present:
		frappe.db.delete(
			"__Auth", {"doctype": SETTINGS, "name": SETTINGS, "fieldname": ("in", ["api_key", "api_keyid"])}
		)
		# Only switch off when the legacy key was cleared now; a re-run must not undo a later enable.
		frappe.db.set_single_value(SETTINGS, "enabled", 0)
	frappe.db.delete("Singles", {"doctype": SETTINGS, "field": "api_keyid"})

	for field, value in NEW_DEFAULTS.items():
		if field not in stored:
			frappe.db.set_single_value(SETTINGS, field, value)
	if stored.get("look_back_days") in OLD_LOOK_BACK_DEFAULTS:
		frappe.db.set_single_value(SETTINGS, "look_back_days", 7)
