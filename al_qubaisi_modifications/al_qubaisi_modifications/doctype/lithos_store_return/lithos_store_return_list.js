// Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
// For license information, please see license.txt

frappe.listview_settings["Lithos Store Return"] = {
	get_indicator(doc) {
		const colours = {
			Held: "red",
			Failed: "red",
			"Waiting for Factory": "orange",
			Returned: "green",
			Voided: "gray",
		};
		return [__(doc.status), colours[doc.status] || "gray", `status,=,${doc.status}`];
	},
};
