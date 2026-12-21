// Copyright (c) 2026, Acube Innoivations Pvt Limited and contributors
// For license information, please see license.txt

frappe.ui.form.on("LithosPOS Settings", {
	refresh(frm) {
		add_store_order_buttons(frm);
		frm.add_custom_button(__("Sync Console"), () => frappe.set_route("lithos-sync-console"));
		frm.add_custom_button(__("Test Connection"), () => {
			frappe.prompt(
				[
					{
						fieldname: "store_id",
						fieldtype: "Link",
						options: "Lithos Store",
						label: __("Store"),
						description: __("Blank uses the first store with sync enabled."),
					},
				],
				(values) =>
					frappe
						.call({
							method: "al_qubaisi_modifications.lithos.test_connection",
							args: values,
							freeze: true,
							freeze_message: __("Asking LithosPOS…"),
						})
						.then((r) => show_test_result(r.message)),
				__("Test Connection"),
				__("Check Yesterday")
			);
		});
	},
});

function show_test_result(t) {
	const esc = frappe.utils.escape_html;
	// <bdi> isolates each amount: the AED symbol is right-to-left text, and without it the
	// browser reorders the numbers around it ("refunds 5 · 0.00 bill(s)").
	const aed = (value) => `<bdi>${format_currency(value, "AED")}</bdi>`;
	const traded = t.transactions > 0 || t.lines > 0;
	const off = t.variance !== null && Math.abs(t.variance) > t.tolerance;

	const rows = [
		[
			__("Environment"),
			`${esc(t.environment || "—")} · ${__("Company ID")} ${esc(t.company_id || "—")}`,
		],
		[
			__("Store"),
			`${esc(t.store)} · ${
				t.store_granted ? __("access granted") : __("not in this key's access")
			}`,
		],
		[__("Day"), frappe.datetime.str_to_user(t.date)],
		[
			__("Item lines"),
			traded ? `${t.lines} · ${__("net")} ${aed(t.net)} · ${__("VAT")} ${aed(t.tax)}` : "—",
		],
		[__("Bills"), traded ? `${t.bills} · ${__("net")} ${aed(t.bills_net)}` : "—"],
		[__("Variance"), t.variance === null ? "—" : aed(t.variance)],
		[
			__("Daily sales"),
			traded
				? [
						`${__("gross")} ${aed(t.gross_sales)}`,
						`${__("net")} ${aed(t.net_sales)}`,
						`${__("refunds")} ${aed(t.refunds)}`,
						`${t.transactions} ${__("bill(s)")}`,
				  ].join(" · ")
				: __("No trading"),
		],
	];

	const notes = [];
	if (!t.store_granted) {
		notes.push(
			__(
				"Store {0} is not in this key's access, so LithosPOS returns no sales for it. Check the Store ID against the LithosPOS store list, or ask the merchant to include the store in the app's access.",
				[esc(t.store)]
			)
		);
	}
	if (off) {
		notes.push(
			__(
				"The item lines and the bills differ by {0}, more than the {1} tolerance. A day like this is held when it is synced.",
				[aed(t.variance), aed(t.tolerance)]
			)
		);
	}
	notes.push(__("Nothing was posted."));

	const table = rows
		.map(
			([label, value]) =>
				`<tr><td class="text-muted" style="width: 30%">${label}</td><td>${value}</td></tr>`
		)
		.join("");

	frappe.msgprint({
		title: __("LithosPOS answered"),
		indicator: !t.store_granted ? "red" : off ? "orange" : "green",
		message: `<table class="table table-bordered table-condensed">${table}</table>${notes
			.map((note) => `<p>${note}</p>`)
			.join("")}`,
	});
}

// Store orders (LithosPOS Full API): sign-in, a test, and an on-demand pull.
function add_store_order_buttons(frm) {
	const callback = `${window.location.origin}/api/method/al_qubaisi_modifications.lithos_full.oauth_callback`;
	frm.set_df_property(
		"full_client_id",
		"description",
		__(
			"From the LithosPOS console: Apps, your Full API app (lp_app_...). Register this redirect URI on the app's OAuth tab, exactly: {0}",
			[`<code>${frappe.utils.escape_html(callback)}</code>`]
		)
	);
	if (frappe.route_options && frappe.route_options.lithos_connected) {
		frappe.show_alert({ message: __("Connected to LithosPOS."), indicator: "green" });
	}
	if (frm.doc.full_client_id && frm.doc.full_auth_mode === "Authorization code") {
		frm.add_custom_button(
			__("Connect to LithosPOS"),
			() =>
				frappe
					.call("al_qubaisi_modifications.lithos_full.authorize_url")
					.then((r) => (window.location.href = r.message)),
			__("Store Orders")
		);
	}
	if (frm.doc.full_client_id) {
		frm.add_custom_button(
			__("Test Store Orders"),
			() =>
				frappe
					.call({
						method: "al_qubaisi_modifications.lithos_full.test_store_orders",
						freeze: true,
						freeze_message: __("Asking LithosPOS…"),
					})
					.then((r) => {
						const t = r.message;
						const rows = t.stores
							.map(
								(s) =>
									`<li>${__(
										"Store {0}: {1} order(s) to the factory in the last 31 days",
										[s.store, s.orders]
									)}<br>${
										s.returns === null
											? __("Returns could not be read")
											: __("{0} return(s) to the factory", [s.returns])
									}${
										s.returns_note
											? ` · ${frappe.utils.escape_html(s.returns_note)}`
											: ""
									}</li>`
							)
							.join("");
						frappe.msgprint({
							title: __("Signed in to merchant {0}", [t.merchant_id]),
							message: rows
								? `<ul>${rows}</ul>`
								: __("No store is set to Pull Purchase Orders to the Factory."),
							indicator: "green",
						});
					}),
			__("Store Orders")
		);
	}
	if (frm.doc.store_orders_enabled) {
		frm.add_custom_button(
			__("Pull Now"),
			() =>
				frappe
					.call("al_qubaisi_modifications.lithos_store_orders.pull_now")
					.then((r) => frappe.show_alert({ message: r.message, indicator: "blue" })),
			__("Store Orders")
		);
		frm.add_custom_button(
			__("Store Order List"),
			() => frappe.set_route("List", "Lithos Store Order"),
			__("Store Orders")
		);
		frm.add_custom_button(
			__("Store Return List"),
			() => frappe.set_route("List", "Lithos Store Return"),
			__("Store Orders")
		);
	}
}
