"""Sales agent: save a draft Quotation when a customer asks for one.

Drafts only. Nothing here submits a Quotation or sends it to the customer; a
member of staff opens it, checks it, and sends it.
"""

import frappe
from frappe.utils import cint, flt

from whatsapp.services import erp

MAX_QTY = 100000


def queue(contact, result: dict, settings) -> bool:
	"""Hand the drafting to a worker so the customer's reply is not held up."""
	items = result.get("quote_items") or []
	# Drafting belongs to the sales agent: switching that off stops it too.
	enabled = cint(settings.create_lead_for_prospects) and cint(settings.get("draft_quotations"))
	if not (items and enabled and erp.is_available()):
		return False

	frappe.enqueue(
		"whatsapp.services.quotation.draft",
		queue="short",
		enqueue_after_commit=True,
		contact_name=contact.name,
		items=items,
	)
	return True


def clean_items(raw, offered: list[dict]) -> list[dict]:
	"""Keep only items the assistant was actually shown, with a sensible quantity."""
	known = {item["item_code"]: item for item in offered}
	merged: dict[str, dict] = {}
	for row in raw if isinstance(raw, list) else []:
		if not isinstance(row, dict):
			continue
		item = known.get(str(row.get("item_code") or "").strip())
		qty = flt(row.get("qty"))
		if item and 0 < qty <= MAX_QTY:
			merged[item["item_code"]] = {"item_code": item["item_code"], "qty": qty, "uom": item["uom"]}
	return list(merged.values())


def draft(contact_name: str, items: list[dict]) -> str | None:
	"""Create the draft, or bring this contact's open draft up to date."""
	settings = frappe.get_cached_doc("WhatsApp Settings")
	user = frappe.session.user
	try:
		frappe.set_user(settings.lead_owner or "Administrator")
		return _draft(contact_name, items, settings)
	except Exception:
		frappe.db.rollback()
		frappe.log_error(frappe.get_traceback(), "WhatsApp quotation draft failed")
		return None
	finally:
		frappe.set_user(user)


def _draft(contact_name: str, items: list[dict], settings) -> str:
	contact = frappe.get_doc("WhatsApp Contact", contact_name, for_update=True)

	existing = contact.draft_quotation
	if existing and frappe.db.get_value("Quotation", existing, "docstatus") == 0:
		doc = frappe.get_doc("Quotation", existing)
		updating = True
	else:
		updating = False
		party_type, party = party_for(contact, settings)
		doc = frappe.new_doc("Quotation")
		doc.quotation_to = party_type
		doc.party_name = party
		doc.company = frappe.defaults.get_global_default("company") or frappe.db.get_value(
			"Company", {}, "name"
		)
		doc.order_type = "Sales"
		doc.selling_price_list = erp.price_list()

	merge_items(doc, items)

	doc.flags.ignore_permissions = True
	doc.set_missing_values()
	doc.save(ignore_permissions=True)
	if updating:
		asked = ", ".join(
			f"{row['item_code']} x {row['qty']:g} {row.get('uom') or ''}".strip() for row in items
		)
		doc.add_comment(
			"Comment",
			frappe._("The customer asked on WhatsApp for: {0}").format(frappe.utils.escape_html(asked)),
		)
	else:
		doc.add_comment("Comment", frappe._("Drafted from a WhatsApp chat. Check it before sending."))

	contact.db_set("draft_quotation", doc.name, update_modified=False)
	frappe.db.commit()
	return doc.name


def merge_items(doc, items: list[dict]) -> None:
	"""Add what the customer asked for, leaving everything else on the draft as staff left it."""
	for row in items:
		current = next((line for line in doc.items if line.item_code == row["item_code"]), None)
		if not current:
			doc.append("items", row)
		elif not row.get("uom") or current.uom == row["uom"]:
			current.qty = row["qty"]
		# Staff changed the unit: the quantities do not compare, so only the comment mentions it.


def party_for(contact, settings) -> tuple[str, str]:
	"""Quote the Customer if we know them, else their Lead, creating one if needed."""
	customer = erp.find_customer(contact)
	if customer:
		return "Customer", customer

	from whatsapp.services import lead

	name = contact.lead or lead.find_existing(contact)
	if not name:
		name = lead.create_lead(
			contact,
			{"summary": contact.ai_summary, "intent": contact.intent, "lead_score": contact.lead_score},
			settings,
		)
	if not name:
		frappe.throw(frappe._("Could not create a Lead for {0}.").format(contact.wa_id))
	contact.db_set("lead", name, update_modified=False)
	return "Lead", name
