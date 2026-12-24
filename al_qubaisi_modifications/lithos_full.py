# Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
# For license information, please see license.txt

"""LithosPOS Full API client: the purchase orders stores raise to the factory.

Docs: https://developer.lithospos.com/docs/products/full-api/purchasing/ and /docs/oauth/.

What the docs say, and what this module assumes where they say nothing:

* The Full API is a separate LithosPOS app from the ADSR one: an app's product is fixed when
  it is created. It signs in with OAuth 2.0, not an X-API-Key, and the merchant travels inside
  the token, so no ``companyId`` is sent.
* Production: authorization code. The merchant's owner approves the app once (Connect to
  LithosPOS on the settings form); the refresh token that comes back rotates on every use and
  lives 100 days from its last rotation. A rotated-out token used again after 60 seconds
  revokes the whole family, so each new one is saved and committed before anything else.
* Sandbox: client credentials on ``/token`` with the demo merchant's id. No refresh token.
* Access tokens last 900 seconds and are cached until a minute before they expire.
* The docs give no response bodies for ``GET /purchase-orders`` or ``GET /items/:id``.
  ``normalise_order`` and ``normalise_item`` read the documented request field names
  (``orderNo``, ``storeId``, ``supplierId``, ``reciveDate``, ``invoNo``, ``purchStatus``,
  ``items[].itemId/variantId/qty/rate``) and a few likely alternatives. Check them against
  the first real sandbox response and tighten them.
* ``purchStatus``: 0 draft, 1 partial, 2 received. ``status``: 1 active, 0 voided.
  A partial receipt is made by editing the order's quantities before receiving it, so the
  quantities on a received order are what arrived.
"""

import base64
import hashlib
import secrets
import time
from urllib.parse import urlencode

import frappe
import requests
from frappe import _
from frappe.utils import cint, flt, get_url, now_datetime

from al_qubaisi_modifications.lithos_adsr import (
	BACKOFF_SECONDS,
	DEFAULT_REQUESTS_PER_MINUTE,
	MAX_ATTEMPTS,
	MAX_REQUESTS_PER_MINUTE,
	PAGE_LIMIT,
	REQUEST_TIMEOUT,
	TRANSIENT_STATUS,
	LithosAPIError,
	error_from,
	read_body,
	retry_after,
	throttle,
)

AUTHORIZE_URL = "https://my.lithospos.com/oauth/authorize"
CLIENT_CREDENTIALS = "Client credentials (sandbox)"
AUTH_CODE = "Authorization code"

TOKEN_CACHE_KEY = "lithos_full_access_token"
STATE_CACHE_KEY = "lithos_full_oauth_state"
STATE_TTL = 600  # the authorization code itself is valid for five minutes
TOKEN_MARGIN = 60  # refresh this many seconds before the access token expires
MAX_PAGES = 50

# purchStatus on a purchase order
PURCH_DRAFT, PURCH_PARTIAL, PURCH_RECEIVED = 0, 1, 2
TYPE_RETURN = "1"  # Type on a row of the transactions view: 0 purchase, 1 purchase return


def callback_url():
	"""The redirect URI to register on the LithosPOS app. Matching is exact."""
	return get_url("/api/method/al_qubaisi_modifications.lithos_full.oauth_callback")


def authorize_base():
	# A site_config override lets a local mock stand in for my.lithospos.com.
	return frappe.conf.get("lithos_authorize_url") or AUTHORIZE_URL


# -- tokens --------------------------------------------------------------------


def save_refresh_token(token, merchant_id=None):
	"""Store a new refresh token and commit at once: the old one is dead from now on."""
	from frappe.utils.password import set_encrypted_password

	set_encrypted_password("LithosPOS Settings", "LithosPOS Settings", token, "full_refresh_token")
	values = {"full_connected_on": now_datetime()}
	if merchant_id:
		values["full_merchant_id"] = str(merchant_id)
	for field, value in values.items():
		frappe.db.set_single_value("LithosPOS Settings", field, value)
	frappe.db.commit()
	frappe.clear_document_cache("LithosPOS Settings", "LithosPOS Settings")


def token_request(url, data):
	"""POST a token request; return the JSON body or raise LithosAPIError. Never logs the body."""
	try:
		response = requests.post(url, data=data, timeout=REQUEST_TIMEOUT)
	except (requests.Timeout, requests.ConnectionError) as e:
		raise LithosAPIError(None, "network", type(e).__name__) from None
	body = read_body(response)
	if response.status_code != 200 or not isinstance(body, dict) or not body.get("access_token"):
		raise error_from(response.status_code, body)
	return body


class FullClient:
	"""One LithosPOS merchant through the Full API app."""

	def __init__(self, settings):
		self.settings = settings
		self.base = (settings.base_url or "").strip().rstrip("/")
		self.client_id = (settings.full_client_id or "").strip()
		self.secret = settings.get_password("full_client_secret", raise_exception=False)
		self.mode = settings.full_auth_mode or AUTH_CODE
		self.merchant_id = str(settings.full_merchant_id or "").strip()
		self.rpm = max(
			1, min(cint(settings.requests_per_minute) or DEFAULT_REQUESTS_PER_MINUTE, MAX_REQUESTS_PER_MINUTE)
		)
		if not (self.base and self.client_id and self.secret):
			frappe.throw(_("LithosPOS Settings needs the Base URL, Full API Client ID and Client Secret."))
		if not self.merchant_id:
			frappe.throw(
				_(
					"LithosPOS Settings has no Merchant ID: press Connect to LithosPOS (or enter it for a sandbox)."
				)
			)
		self.session = requests.Session()
		self.session.headers.update({"Accept": "application/json"})

	def __repr__(self):
		return f"<FullClient merchant={self.merchant_id} client={self.client_id}>"

	# -- auth ------------------------------------------------------------------

	def token(self, force=False):
		cache = frappe.cache()
		key = f"{TOKEN_CACHE_KEY}:{self.merchant_id}"
		if not force:
			cached = cache.get_value(key, expires=True)
			if cached:
				return cached
		# One worker refreshes at a time: two refreshing the same rotating token would
		# revoke it for everyone.
		from frappe.utils.synchronization import filelock

		with filelock("lithos_full_token", timeout=60):
			cached = None if force else cache.get_value(key, expires=True)
			if cached:
				return cached
			body = self._mint()
			ttl = max(30, cint(body.get("expires_in") or 900) - TOKEN_MARGIN)
			cache.set_value(key, body["access_token"], expires_in_sec=ttl)
			return body["access_token"]

	def _mint(self):
		if self.mode == CLIENT_CREDENTIALS:
			return token_request(
				f"{self.base}/token",
				{
					"grant_type": "client_credentials",
					"client_id": self.client_id,
					"client_secret": self.secret,
					"merchant_id": self.merchant_id,
				},
			)
		refresh = self.settings.get_password("full_refresh_token", raise_exception=False)
		if not refresh:
			raise LithosAPIError(
				None,
				"oauth.not_connected",
				_("Not connected yet: press Connect to LithosPOS in LithosPOS Settings."),
			)
		body = token_request(
			f"{self.base}/oauth/token",
			{
				"grant_type": "refresh_token",
				"refresh_token": refresh,
				"client_id": self.client_id,
				"client_secret": self.secret,
			},
		)
		if body.get("refresh_token"):
			save_refresh_token(body["refresh_token"])
			# The cached settings still hold the old token; the next refresh must read the new one.
			self.settings = frappe.get_doc("LithosPOS Settings")
		return body

	# -- transport -------------------------------------------------------------

	def get(self, path, **params):
		"""GET ``{base}/{path}``; return the parsed JSON body. Retries like the ADSR client."""
		return self.call("get", path, params=params)

	def patch(self, path, body):
		"""PATCH ``{base}/{path}`` with a JSON body. LithosPOS rejects unknown properties with 400."""
		return self.call("patch", path, body=body)

	def call(self, verb, path, params=None, body=None):
		params = {k: v for k, v in (params or {}).items() if v is not None}
		url = f"{self.base}/{path.lstrip('/')}"
		logger = frappe.logger("lithos")
		label = f"LithosPOS Full {verb.upper()} {path}"
		renewed = False
		attempt = 0
		while True:
			attempt += 1
			throttle(self.rpm)
			wait = None
			headers = {"Authorization": f"Bearer {self.token()}"}
			try:
				if verb == "get":
					response = self.session.get(url, params=params, timeout=REQUEST_TIMEOUT, headers=headers)
				else:
					response = getattr(self.session, verb)(
						url, json=body, timeout=REQUEST_TIMEOUT, headers=headers
					)
			except (requests.Timeout, requests.ConnectionError) as e:
				error = LithosAPIError(None, "network", type(e).__name__)
			else:
				logger.debug(f"{label} {params} -> {response.status_code}")
				data = read_body(response)
				if 200 <= response.status_code < 300:
					return data
				error = error_from(response.status_code, data)
				# An access token can die early (revoked, rotated); mint one new one and retry.
				if response.status_code == 401 and not renewed:
					renewed = True
					attempt = 0
					frappe.cache().delete_value(f"{TOKEN_CACHE_KEY}:{self.merchant_id}")
					continue
				if response.status_code not in TRANSIENT_STATUS:
					raise error
				wait = retry_after(response)
			if attempt >= MAX_ATTEMPTS:
				error.permanent = False
				raise error
			wait = wait if wait is not None else BACKOFF_SECONDS[attempt - 1]
			logger.warning(f"{label} attempt {attempt} failed ({error}); retrying in {wait}s")
			time.sleep(wait)

	def paged(self, path, **params):
		rows = []
		for page in range(1, MAX_PAGES + 1):
			body = self.get(path, page=page, limit=PAGE_LIMIT, **params)
			batch = data_of(body)
			if not isinstance(batch, list):
				raise LithosAPIError(200, "unexpected_shape", _("{0} returned no list.").format(path))
			rows.extend(batch)
			total = cint(((body.get("meta") if isinstance(body, dict) else None) or {}).get("total"))
			if len(batch) < PAGE_LIMIT or (total and len(rows) >= total):
				return rows
		raise LithosAPIError(
			None, "too_many_pages", _("{0} did not finish within {1} pages.").format(path, MAX_PAGES)
		)

	# -- purchasing ------------------------------------------------------------

	def purchase_orders(self, store_id, supplier_id, from_date, to_date):
		"""Every purchase order (voided ones too) to one supplier, by document date: of one store,
		or of every store when ``store_id`` is None."""
		return self.paged(
			"purchase-orders",
			storeId=str(store_id) if store_id else None,
			supplierId=str(supplier_id),
			fromDate=str(from_date),
			toDate=str(to_date),
			includeVoided="true",
		)

	def purchase_transactions(self, store_id, supplier_id, from_date, to_date):
		"""The supplier's transactions view: purchases and purchase returns, each row with a Type."""
		return self.paged(
			"purchase-orders",
			storeId=str(store_id) if store_id else None,
			supplierId=str(supplier_id),
			fromDate=str(from_date),
			toDate=str(to_date),
			includeVoided="true",
			transactions="true",
		)

	def purchase_returns(self, store_id, supplier_id, from_date, to_date):
		"""Goods sent back to one supplier. Read only: the API has no way to make a return."""
		rows = self.purchase_transactions(store_id, supplier_id, from_date, to_date)
		return [row for row in rows if text(pick(row, "type")) == TYPE_RETURN]

	def purchase_order(self, po_id):
		body = self.get(f"purchase-orders/{po_id}")
		data = data_of(body)
		if isinstance(data, dict) and isinstance(data.get("master"), dict):
			# GET /purchase-orders/:id answers {"master": {...}, "details": [lines], "expenses": []},
			# and the master carries no id of its own.
			data = {**data["master"], "details": data.get("details") or [], "ID": po_id}
		if not isinstance(data, dict):
			raise LithosAPIError(
				200, "unexpected_shape", _("Purchase order {0} came back empty.").format(po_id)
			)
		return data

	def update_purchase_order(self, po_id, body):
		"""PATCH a purchase order. ``items``, when sent, is the order's new set of lines."""
		return self.patch(f"purchase-orders/{po_id}", body)

	def receive_purchase_order(self, po_id, invoice_no, items):
		"""Receive stock against an order: each item's recivedQty is what arrives in this call."""
		return self.patch(f"purchase-orders/{po_id}/receive", {"invoNo": invoice_no, "items": items})

	def item(self, item_id):
		body = self.get(f"items/{item_id}")
		data = data_of(body)
		if isinstance(data, list):
			data = data[0] if data else None
		return data if isinstance(data, dict) else None


def data_of(body):
	"""The payload of a response: ``{"data": ...}`` or the bare body."""
	if isinstance(body, dict) and "data" in body:
		return body["data"]
	return body


# -- response normalisation ----------------------------------------------------


def pick(row, *keys, default=None):
	"""The first non-empty value under any of ``keys``. LithosPOS mixes key styles between
	endpoints (``storeId`` in the docs, ``StoreId`` and ``ID`` in real list responses), so a key
	that is not found as written is looked up again ignoring case."""
	folded = None
	for key in keys:
		value = row.get(key)
		if value in (None, ""):
			if folded is None:
				folded = {str(k).lower(): v for k, v in row.items()}
			value = folded.get(key.lower())
		if value not in (None, ""):
			return value
	return default


def text(value):
	if value is None:
		return ""
	if isinstance(value, float) and value.is_integer():
		value = int(value)
	return str(value).strip()


def normalise_order(raw):
	"""A purchase order as this integration reads it, whatever the exact response keys are."""
	lines = pick(raw, "items", "lines", "details", "purchaseItems", "purchaseDetails", default=None)
	# Real list rows carry Status as text ("Done") and StatusCode as the 1 active / 0 voided flag.
	status = pick(raw, "statusCode", "status", default=1)
	voided = (
		bool(pick(raw, "isVoid", "voided", "isVoided", default=False))
		or text(status) == "0"
		or text(pick(raw, "status")).lower() in ("void", "voided", "cancelled", "canceled")
	)
	return frappe._dict(
		id=text(pick(raw, "id", "purchId", "purchaseId", "purchaseOrderId")),
		order_no=text(pick(raw, "orderNo", "order_no", "purchNo")),
		store_id=text(pick(raw, "storeId", "store_id")),
		supplier_id=text(pick(raw, "supplierId", "supplier_id")),
		date=pick(raw, "date", "orderDate"),
		recive_date=pick(raw, "reciveDate", "receiveDate", "receivedDate"),
		invoice_no=text(pick(raw, "invoNo", "invNo", "invoiceNo")),
		narration=text(pick(raw, "narration", "remarks")),
		purch_status=cint(pick(raw, "purchStatus", "purch_status", default=PURCH_DRAFT)),
		voided=voided,
		lines=None if lines is None else [normalise_line(line) for line in lines if isinstance(line, dict)],
	)


def normalise_line(raw):
	item = pick(raw, "item")  # "Item" (the name) on real GET /purchase-orders/:id lines
	nested = item if isinstance(item, dict) else {}
	return frappe._dict(
		line_id=text(pick(raw, "id", "lineId", "purchItemId")),
		item_id=text(pick(raw, "itemId", "item_id") or nested.get("id")),
		variant_id=text(pick(raw, "variantId", "variant_id", "skuId")),
		item_name=text(
			pick(raw, "itemName", "name") or (item if isinstance(item, str) else nested.get("item"))
		),
		barcode=text(pick(raw, "barcode") or nested.get("barcode")),
		sku=text(pick(raw, "ItemCode", "itemCode", "sku") or nested.get("ItemCode")),
		qty=flt(pick(raw, "qty", "quantity", default=0)),
		rate=flt(pick(raw, "rate", default=0)),
	)


def normalise_return(raw):
	"""A purchase return from the transactions view. LithosPOS does not document its keys.
	Real rows (seen 2026-12-24) hold no items; the item keys here are likely ones, not seen yet."""
	order = normalise_order(raw)
	lines = pick(raw, "items", "lines", "details", "returnItems", "purchaseItems", "purchaseDetails")
	order.raw = raw
	order.id = text(pick(raw, "purchReturnId", "purchaseReturnId", "returnId", "id"))
	order.return_no = text(pick(raw, "returnNo", "purchReturnNo", "invoNo", "orderNo"))
	order.po_id = text(pick(raw, "purchId", "purchaseId", "purchaseOrderId", "poId", "orderId"))
	order.lines = [normalise_line(line) for line in lines or [] if isinstance(line, dict)]
	for line, source in zip(order.lines, [line for line in lines or [] if isinstance(line, dict)], strict=True):
		# A quantity named as returned wins over a plain qty, which may be what was bought.
		line.qty = abs(flt(pick(source, "returnQty", "returnedQty", "retQty", default=line.qty)))
	return order


def normalise_item(raw, variant_id=None):
	"""(name, barcode, sku) of a catalogue item, or of its variant when one is named."""
	if not raw:
		return "", "", ""
	name, barcode, sku = text(raw.get("item")), text(raw.get("barcode")), text(raw.get("ItemCode"))
	if variant_id:
		variants = raw.get("variants")
		if isinstance(variants, dict):
			variants = variants.get("skus") or []
		for variant in variants or []:
			if text(variant.get("id")) == text(variant_id):
				barcode = text(variant.get("barcode")) or barcode
				sku = text(pick(variant, "ItemCode", "itemCode")) or sku
				label = text(pick(variant, "variant", "options"))
				name = (
					f"{name} {label}".strip()
					if label and not isinstance(variant.get("options"), list)
					else name
				)
				break
	return name, barcode, sku


# -- OAuth connect -------------------------------------------------------------


@frappe.whitelist()
def authorize_url():
	"""Where to send the merchant's owner to approve the Full API app (PKCE, S256)."""
	frappe.only_for(("System Manager", "Lithos Manager"))
	settings = frappe.get_doc("LithosPOS Settings")
	if not settings.full_client_id:
		frappe.throw(_("Enter the Full API Client ID and Client Secret, and save, first."))
	state = secrets.token_urlsafe(24)
	verifier = secrets.token_urlsafe(64)[:96]
	challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
	frappe.cache().set_value(
		f"{STATE_CACHE_KEY}:{state}",
		{"verifier": verifier, "user": frappe.session.user},
		expires_in_sec=STATE_TTL,
	)
	query = {
		"response_type": "code",
		"client_id": settings.full_client_id.strip(),
		"redirect_uri": callback_url(),
		"state": state,
		"code_challenge": challenge,
		"code_challenge_method": "S256",
	}
	return f"{authorize_base()}?{urlencode(query)}"


@frappe.whitelist()
def oauth_callback(code=None, state=None, merchant_id=None, error=None, **kwargs):
	"""LithosPOS sends the owner back here after they approve (or decline) the app."""
	frappe.only_for(("System Manager", "Lithos Manager"))
	saved = frappe.cache().get_value(f"{STATE_CACHE_KEY}:{state}", expires=True) if state else None
	frappe.cache().delete_value(f"{STATE_CACHE_KEY}:{state}")
	if not saved or saved.get("user") != frappe.session.user:
		frappe.throw(
			_("This sign-in link has expired or was not started here. Press Connect to LithosPOS again.")
		)
	if error or not code:
		frappe.throw(_("LithosPOS did not connect: {0}.").format(error or _("no authorization code")))

	settings = frappe.get_doc("LithosPOS Settings")
	body = token_request(
		f"{settings.base_url.rstrip('/')}/oauth/token",
		{
			"grant_type": "authorization_code",
			"code": code,
			"redirect_uri": callback_url(),
			"client_id": settings.full_client_id.strip(),
			"client_secret": settings.get_password("full_client_secret"),
			"code_verifier": saved["verifier"],
		},
	)
	merchant = body.get("merchant_id") or merchant_id
	save_refresh_token(body["refresh_token"], merchant)
	frappe.cache().set_value(
		f"{TOKEN_CACHE_KEY}:{merchant}",
		body["access_token"],
		expires_in_sec=max(30, cint(body.get("expires_in") or 900) - TOKEN_MARGIN),
	)
	frappe.local.response["type"] = "redirect"
	frappe.local.response["location"] = "/app/lithospos-settings?lithos_connected=1"


@frappe.whitelist()
def test_store_orders():
	"""Sign in and list the last 31 days of factory orders for each store set to pull them."""
	from frappe.utils import add_days, today

	frappe.only_for(("System Manager", "Lithos Manager"))
	settings = frappe.get_doc("LithosPOS Settings")
	client = FullClient(settings)
	try:
		client.token(force=True)
	except LithosAPIError as e:
		hint = ""
		if e.code in ("developer.invalid_client", "invalid_client", "oauth.invalid_client"):
			hint = _(
				"Check the Full API Client ID and Client Secret (rotate the secret in the LithosPOS console if unsure)."
			)
		elif e.code in ("developer.use_oauth", "unauthorized_client"):
			hint = _("This is a production app: set Full API Sign-in to Authorization code and Connect.")
		frappe.throw(
			_("LithosPOS refused the sign-in: {0}").format(e) + (f"<br><br>{hint}" if hint else ""),
			title=_("Store orders sign-in failed"),
		)
	result = []
	for store in frappe.get_all("Lithos Store", filters={"store_orders": 1}, pluck="name", order_by="name"):
		try:
			orders = client.purchase_orders(
				store, settings.factory_supplier_id, add_days(today(), -31), today()
			)
		except LithosAPIError as e:
			frappe.throw(
				_("Signed in to merchant {0}, but listing store {1}'s orders failed: {2}").format(
					client.merchant_id, store, e
				),
				title=_("Store orders test failed"),
			)
		result.append({"store": store, "orders": len(orders), **returns_seen(client, settings, store)})
	return {"merchant_id": client.merchant_id, "stores": result}


def returns_seen(client, settings, store):
	"""Whether LithosPOS lists this store's returns, and the names (not values) of what one holds."""
	from frappe.utils import add_days, today

	try:
		rows = client.purchase_transactions(store, settings.factory_supplier_id, add_days(today(), -31), today())
	except LithosAPIError as e:
		return {"returns": None, "returns_note": str(e)}
	if rows and all(pick(row, "type") is None for row in rows):
		return {"returns": None, "returns_note": _("LithosPOS did not say which rows are returns")}
	returns = [row for row in rows if text(pick(row, "type")) == TYPE_RETURN]
	if not returns:
		return {"returns": 0}
	row = returns[0]
	readable = normalise_return(row)
	note = _("items can be read") if readable.lines else _("no items in the list: enter them on each Held return")
	note = f"{note}. {', '.join(field_names(row))}"
	if not readable.lines:
		bought = next((r for r in rows if text(pick(r, "type")) == "0"), None)
		note += f". {opened(client, _('Return opened by its Id'), row)}"
		if bought:
			note += f". {opened(client, _('A purchase opened by its Id'), bought)}"
	return {"returns": len(returns), "returns_note": note}


def field_names(row):
	return list(row) + [
		f"{k}[].{f}" for k, v in row.items() if isinstance(v, list) and v and isinstance(v[0], dict) for f in v[0]
	]


def opened(client, label, row):
	"""What GET /purchase-orders/:id answers for a row of the transactions view: names, not values.

	Returns and purchases may be numbered separately, so a return's id can open some other purchase:
	say which header values agree with the row."""
	try:
		found = client.purchase_order(text(pick(row, "id")))
	except LithosAPIError as e:
		return f"{label}: {e}"
	same = [
		f"{key} {_('same') if text(pick(row, key)) == text(pick(found, key)) else _('DIFFERENT')}"
		for key in ("OrderNo", "Date", "StoreId", "GrandAmount")
		if pick(row, key) is not None and pick(found, key) is not None
	]
	return f"{label}: {', '.join(same) or _('nothing to compare')}; {', '.join(field_names(found))}"
