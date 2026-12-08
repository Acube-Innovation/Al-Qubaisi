# Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

# ADSR keys say which LithosPOS environment they belong to. A sandbox key against a live
# company (or the reverse) fails with partner.env_mismatch, so show the environment on the form.
KEY_PREFIXES = {"lp_ak_pk_": "Production", "lp_ak_sb_": "Sandbox"}
MAX_REQUESTS_PER_MINUTE = 300  # LithosPOS app-wide limit


class LithosPOSSettings(Document):
	def validate(self):
		# Trailing slashes would double up when the report path is appended.
		self.base_url = (self.base_url or "").strip().rstrip("/")
		if self.base_url and not self.base_url.startswith("https://"):
			frappe.throw(_("Base URL must start with https://"))

		self.company_id = (self.company_id or "").strip()
		if self.company_id and not self.company_id.isdigit():
			frappe.throw(_("Company ID must be numeric."))
		if self.enabled and not self.company_id:
			frappe.throw(_("Company ID is required while the integration is enabled."))

		if self.requests_per_minute is not None and not (
			1 <= cint(self.requests_per_minute) <= MAX_REQUESTS_PER_MINUTE
		):
			frappe.throw(_("Requests per Minute must be between 1 and {0}.").format(MAX_REQUESTS_PER_MINUTE))

		self.validate_api_key()
		self.validate_store_orders()

	def validate_store_orders(self):
		self.full_client_id = (self.full_client_id or "").strip()
		self.factory_supplier_id = (self.factory_supplier_id or "").strip()
		self.full_merchant_id = (self.full_merchant_id or "").strip()
		if self.full_client_id and not self.full_client_id.startswith("lp_app_"):
			frappe.throw(_("Full API Client ID must start with lp_app_ (from the LithosPOS console)."))
		if self.full_auth_mode == "Client credentials (sandbox)" and self.full_client_id.startswith(
			"lp_app_pk"
		):
			frappe.throw(
				_("Client credentials work on sandbox apps only. Use Authorization code for this app.")
			)
		if not self.store_orders_enabled:
			return
		if self.factory_supplier_id and not self.factory_supplier_id.isdigit():
			frappe.throw(_("Factory Supplier ID must be the numeric LithosPOS supplier id."))
		if (
			self.factory_warehouse
			and frappe.db.get_value("Warehouse", self.factory_warehouse, "company") != self.factory_company
		):
			frappe.throw(_("Factory Warehouse must belong to {0}.").format(self.factory_company))
		if not (self.full_client_id and self.get_password("full_client_secret", raise_exception=False)):
			frappe.throw(_("Pulling store orders needs the Full API Client ID and Client Secret."))

	def validate_api_key(self):
		# Before save, a Password field holds the new value if it was typed, or asterisks if it
		# was left alone. Only a typed value can be checked, and it is never echoed back.
		key = (self.api_key or "").strip()
		if not key or self.is_dummy_password(key):
			return
		self.api_key = key
		environment = next((env for prefix, env in KEY_PREFIXES.items() if key.startswith(prefix)), None)
		if not environment:
			frappe.throw(_("ADSR API Key must start with lp_ak_pk_ (production) or lp_ak_sb_ (sandbox)."))
		self.key_environment = environment
