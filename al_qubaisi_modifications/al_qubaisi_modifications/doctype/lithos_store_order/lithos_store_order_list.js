// Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
// For license information, please see license.txt

frappe.listview_settings["Lithos Store Order"] = {
	get_indicator(doc) {
		const colours = {
			Held: "red",
			Failed: "red",
			"Sales Order Draft": "orange",
			"Sales Order Submitted": "blue",
			"Received in LithosPOS": "purple",
			"Stock Received": "green",
			Voided: "gray",
		};
		return [__(doc.status), colours[doc.status] || "gray", `status,=,${doc.status}`];
	},
};
