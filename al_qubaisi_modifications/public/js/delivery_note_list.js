// Goods a store sends back when nobody knows the delivery they came on (store_returns.py finds it).
// Is Return is read-only on the form, so a return without a Delivery Note has to start here.
{
	const settings = (frappe.listview_settings["Delivery Note"] ??= {});
	const erpnext_onload = settings.onload;
	settings.onload = function (listview) {
		erpnext_onload?.call(this, listview);
		if (frappe.model.can_create("Delivery Note")) {
			listview.page.add_inner_button(__("Store Return"), () =>
				frappe.model.with_doctype("Delivery Note", () => {
					// frappe.new_doc drops defaults for read-only fields.
					const doc = frappe.model.get_new_doc("Delivery Note");
					doc.is_return = 1;
					frappe.set_route("Form", doc.doctype, doc.name);
				})
			);
		}
	};
}
