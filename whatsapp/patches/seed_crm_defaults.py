"""Give existing sites the defaults of the CRM agent settings, and their chats a preview.

Frappe only applies a Single's defaults when it is first created. Nothing here
switches an agent on.
"""

import frappe

FIELDS = (
	"erp_data_enabled",
	"erp_show_stock",
	"staff_pause_minutes",
	"reminder_days",
	"reminder_daily_limit",
	"reminder_message",
)


def execute() -> None:
	stored = frappe.db.get_singles_dict("WhatsApp Settings")
	meta = frappe.get_meta("WhatsApp Settings")
	for fieldname in FIELDS:
		if fieldname not in stored:
			frappe.db.set_single_value("WhatsApp Settings", fieldname, meta.get_field(fieldname).default)

	for name in frappe.get_all("WhatsApp Contact", filters={"last_message": ["is", "not set"]}, pluck="name"):
		text = frappe.db.get_value(
			"WhatsApp Chat Message", {"contact": name}, "message", order_by="creation desc"
		)
		if text:
			frappe.db.set_value("WhatsApp Contact", name, "last_message", text[:140], update_modified=False)
