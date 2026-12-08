// Al-Qubaisi: pull items into a Sales Order from a "Sales Order" purpose
// Material Request via "Get Items From > Material Request".

frappe.ui.form.on("Sales Order", {
	refresh(frm) {
		show_store_order(frm);
		if (frm.doc.docstatus !== 0) {
			return;
		}

		frm.add_custom_button(
			__("Material Request"),
			() => {
				erpnext.utils.map_current_doc({
					method: "al_qubaisi_modifications.overrides.material_request.make_sales_order",
					source_doctype: "Material Request",
					target: frm,
					setters: {
						customer: frm.doc.customer || undefined,
					},
					get_query_filters: {
						docstatus: 1,
						material_request_type: "Sales Order",
						per_ordered: ["<", 99.99],
						company: frm.doc.company,
					},
				});
			},
			__("Get Items From")
		);
	},
});

// A Sales Order drafted from a store's purchase order in LithosPOS.
function show_store_order(frm) {
	if (!frm.doc.custom_lithos_store_order) return;
	frm.set_df_property("customer", "read_only", 1);
	frm.set_df_property("company", "read_only", 1);
	frappe.db
		.get_value("Lithos Store Order", frm.doc.custom_lithos_store_order, [
			"store",
			"order_no",
			"status",
		])
		.then(({ message: o }) => {
			if (!o) return;
			const link = `<a href="/app/lithos-store-order/${encodeURIComponent(
				frm.doc.custom_lithos_store_order
			)}">${frappe.utils.escape_html(o.order_no)}</a>`;
			frm.dashboard.set_headline_alert(
				__("Store {0} ordered this in LithosPOS (order {1}, {2}).", [
					frappe.utils.escape_html(o.store),
					link,
					__(o.status),
				]) + (frm.doc.docstatus === 0 ? " " + __("Check the quantities and submit.") : ""),
				"blue"
			);
		});
}
