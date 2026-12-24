// Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
// For license information, please see license.txt

frappe.ui.form.on("Lithos Store Return", {
	setup(frm) {
		frm.set_query("store_order", () => ({ filters: { store: frm.doc.store } }));
	},
	refresh(frm) {
		if (frm.is_new()) return;
		if (
			["Held", "Failed"].includes(frm.doc.status) &&
			frappe.user.has_role(["System Manager", "Lithos Manager"])
		) {
			frm.add_custom_button(__("Try Again"), async () => {
				if (frm.is_dirty()) await frm.save();
				await frappe
					.call({
						method: "al_qubaisi_modifications.al_qubaisi_modifications.doctype.lithos_store_return.lithos_store_return.try_again",
						args: { name: frm.doc.name },
						freeze: true,
					})
					.then(() => frm.reload_doc());
			});
		}
		if (frm.doc.message) {
			const colour = ["Held", "Failed"].includes(frm.doc.status) ? "red" : "blue";
			frm.dashboard.set_headline_alert(frappe.utils.escape_html(frm.doc.message), colour);
		}
	},
});
