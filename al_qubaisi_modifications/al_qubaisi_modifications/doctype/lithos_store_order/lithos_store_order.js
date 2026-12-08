// Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
// For license information, please see license.txt

frappe.ui.form.on("Lithos Store Order", {
	refresh(frm) {
		if (frm.is_new()) return;
		if (frappe.user.has_role(["System Manager", "Lithos Manager"])) {
			frm.add_custom_button(__("Pull Again"), () =>
				frappe
					.call({
						method: "al_qubaisi_modifications.al_qubaisi_modifications.doctype.lithos_store_order.lithos_store_order.pull_now",
						args: { name: frm.doc.name },
						freeze: true,
						freeze_message: __("Asking LithosPOS…"),
					})
					.then(() => frm.reload_doc())
			);
		}
		if (
			["Pending", "Failed"].includes(frm.doc.lithos_receipt) &&
			frappe.user.has_role(["System Manager", "Lithos Manager"])
		) {
			frm.add_custom_button(__("Send Receipt to LithosPOS"), () =>
				frappe
					.call({
						method: "al_qubaisi_modifications.al_qubaisi_modifications.doctype.lithos_store_order.lithos_store_order.send_receipt",
						args: { name: frm.doc.name },
						freeze: true,
						freeze_message: __("Receiving in LithosPOS…"),
					})
					.then(() => frm.reload_doc())
			);
		}
		if (frm.doc.lithos_receipt === "Failed" && frm.doc.lithos_receipt_message) {
			frm.dashboard.add_comment(
				__("Not received in LithosPOS yet: {0}", [frappe.utils.escape_html(frm.doc.lithos_receipt_message)]),
				"red",
				true
			);
		}
		if (frm.doc.message) {
			const colour = ["Held", "Failed"].includes(frm.doc.status) ? "red" : "blue";
			frm.dashboard.set_headline_alert(frappe.utils.escape_html(frm.doc.message), colour);
		}
	},
});
