"""Endpoints behind the WhatsApp CRM screen (/desk/whatsapp-crm).

Reading chats needs read on WhatsApp Contact, replying needs create on WhatsApp
Chat Message, and switching agents needs write on WhatsApp Settings, so access
is managed with ordinary role permissions.
"""

import frappe
from frappe import _
from frappe.utils import add_days, add_to_date, cint, fmt_money, get_datetime, now_datetime, nowdate

from whatsapp.services import ai, erp, reminders
from whatsapp.services.messaging import send_message

DAYS = 14
STAGES = ("New", "Qualified", "Quoted", "Won", "Lost")
CONTACT = "WhatsApp Contact"
MESSAGE = "WhatsApp Chat Message"
SETTINGS = "WhatsApp Settings"

# Agent on the screen -> the setting that switches it.
AGENTS = {
	"assistant": "ai_enabled",
	"sales": "create_lead_for_prospects",
	"payments": "payment_reminders_enabled",
	"helper": "ai_qualify_leads",
}


def can_read() -> None:
	frappe.has_permission(CONTACT, "read", throw=True)
	frappe.has_permission(MESSAGE, "read", throw=True)


def get_contact(name: str, ptype: str = "read"):
	doc = frappe.get_doc(CONTACT, name)
	doc.check_permission(ptype)
	return doc


@frappe.whitelist()
def overview() -> dict:
	"""Everything the AI agents tab shows."""
	can_read()
	settings = frappe.get_cached_doc(SETTINGS)
	since = add_days(nowdate(), -(DAYS - 1))
	return {
		"can_manage": bool(frappe.has_permission(SETTINGS, "write")),
		"has_erpnext": erp.is_available(),
		"setup": setup_steps(settings),
		"agents": {
			"assistant": assistant_stats(settings, since),
			"sales": sales_stats(settings, since),
			"payments": payment_stats(settings, since),
			"helper": helper_stats(settings, since),
		},
		"chart": replies_per_day(since),
		"latest": latest_chat(),
		"unread": unread_total(),
	}


def setup_steps(settings) -> list[dict]:
	"""What still stands between this site and a working assistant."""
	accounts = [row for row in settings.accounts if row.enabled and row.instance_id]
	return [
		{
			"label": _("Connect your WhatsApp number"),
			"done": bool(settings.enabled and any(row.connection_state == "connected" for row in accounts)),
		},
		{
			"label": _("Receive incoming messages"),
			"done": bool(settings.webhook_enabled and receives(settings)),
		},
		{
			"label": _("Add the AI provider's API key"),
			"done": bool(settings.get_password("ai_api_key", raise_exception=False)),
		},
		{
			"label": _("Describe your business to the assistant"),
			"done": bool((settings.business_context or "").strip()),
		},
	]


def receives(settings) -> bool:
	from whatsapp.api.client import NERGAA, provider_of

	return provider_of(settings) != NERGAA or bool(settings.nergaa_webhook_id)


def assistant_stats(settings, since) -> dict:
	row = frappe.db.sql(
		"""select count(*) as replies,
			avg(case when i.creation is not null
				then timestampdiff(microsecond, i.creation, o.creation) / 1000000 end) as seconds
		from `tabWhatsApp Chat Message` o
		left join `tabWhatsApp Chat Message` i on i.name = o.in_reply_to
		where o.direction = 'Outgoing' and o.generated_by_ai = 1 and o.status != 'Failed' and o.creation >= %s""",
		since,
		as_dict=True,
	)[0]
	return {
		"on": bool(settings.enabled and settings.auto_reply_enabled and settings.ai_enabled),
		"replies": cint(row.replies),
		"seconds": round(float(row.seconds), 1) if row.seconds is not None else None,
		"handed_over": frappe.db.count(
			MESSAGE, {"direction": "Incoming", "needs_human": 1, "creation": [">=", since]}
		),
	}


def sales_stats(settings, since) -> dict:
	leads = quotes = 0
	recent = []
	if erp.is_available():
		leads = frappe.db.sql(
			"""select count(distinct l.name) from `tabLead` l
			join `tabWhatsApp Contact` c on c.lead = l.name where l.creation >= %s""",
			since,
		)[0][0]
		quotes = frappe.db.sql(
			"""select count(distinct reference_name) from `tabWhatsApp Chat Message`
			where direction = 'Outgoing' and status != 'Failed'
			and reference_doctype = 'Quotation' and creation >= %s""",
			since,
		)[0][0]
		recent = [
			{"title": row.contact_name or row.wa_id, "note": _(row.crm_stage), "contact": row.name}
			for row in frappe.get_all(
				CONTACT,
				filters={"crm_stage": ["in", STAGES]},
				fields=["name", "contact_name", "wa_id", "crm_stage"],
				order_by="last_message_on desc",
				limit=3,
			)
		]
	return {
		"on": bool(settings.create_lead_for_prospects),
		"drafts": bool(settings.get("draft_quotations")),
		"leads": cint(leads),
		"quotes": cint(quotes),
		"recent": recent,
	}


def payment_stats(settings, since) -> dict:
	sent = paid = 0
	recent = []
	if erp.is_available():
		sent = frappe.db.count(
			MESSAGE, {"agent": reminders.AGENT, "status": ["!=", "Failed"], "creation": [">=", since]}
		)
		invoices = {}
		for keys in frappe.get_all(
			MESSAGE,
			filters={"agent": reminders.AGENT, "status": ["!=", "Failed"], "creation": [">=", since]},
			pluck="agent_key",
			order_by="creation desc",
		):
			for part in (keys or "").split("|"):
				if ":" in part:
					invoices.setdefault(part.rsplit(":", 1)[0], None)
		if invoices:
			rows = {
				row.name: row
				for row in frappe.get_all(
					"Sales Invoice",
					filters={"name": ["in", list(invoices)], "docstatus": 1},
					fields=["name", "outstanding_amount"],
				)
			}
			paid = sum(1 for row in rows.values() if row.outstanding_amount <= 0)
			recent = [
				{"title": name, "note": _("Paid") if rows[name].outstanding_amount <= 0 else _("Reminded")}
				for name in invoices
				if name in rows
			][:3]
	return {
		"on": bool(settings.get("payment_reminders_enabled")),
		"sent": sent,
		"paid": paid,
		"recent": recent,
	}


def helper_stats(settings, since) -> dict:
	tagged = frappe.db.sql(
		"""select count(distinct contact) from `tabWhatsApp Chat Message`
		where direction = 'Incoming' and ifnull(intent, '') != '' and creation >= %s""",
		since,
	)[0][0]
	return {
		"on": bool(settings.ai_qualify_leads),
		"tagged": cint(tagged),
		"waiting": frappe.db.count(CONTACT, {"needs_human": 1}),
		"recent": [
			{"title": row.contact_name or row.wa_id, "note": row.intent, "contact": row.name}
			for row in frappe.get_all(
				CONTACT,
				filters={"intent": ["is", "set"]},
				fields=["name", "contact_name", "wa_id", "intent"],
				order_by="last_message_on desc",
				limit=3,
			)
		],
	}


def replies_per_day(since) -> list[dict]:
	counts = dict(
		frappe.db.sql(
			"""select date(creation), count(*) from `tabWhatsApp Chat Message`
			where direction = 'Outgoing' and generated_by_ai = 1 and status != 'Failed' and creation >= %s
			group by date(creation)""",
			since,
		)
	)
	days = [frappe.utils.getdate(add_days(since, i)) for i in range(DAYS)]
	return [{"date": str(day), "count": cint(counts.get(day))} for day in days]


def latest_chat() -> dict | None:
	"""The chat the assistant answered last, as a preview."""
	last = frappe.db.get_value(MESSAGE, {"generated_by_ai": 1}, "contact", order_by="creation desc")
	if not last:
		return None
	contact = frappe.db.get_value(CONTACT, last, ["name", "contact_name", "wa_id"], as_dict=True)
	if not contact:
		return None
	return {
		"contact": contact.name,
		"title": contact.contact_name or contact.wa_id,
		"messages": fetch_messages(contact.name, limit=4),
	}


def unread_total() -> int:
	return frappe.db.count(CONTACT, {"unread_count": [">", 0], "blocked": 0})


@frappe.whitelist(methods=["POST"])
def set_agent(agent: str, on: int | str | bool) -> dict:
	"""Switch one agent on or off."""
	frappe.has_permission(SETTINGS, "write", throw=True)
	if agent not in AGENTS:
		frappe.throw(_("Unknown agent {0}.").format(agent))

	settings = frappe.get_doc(SETTINGS)
	on = cint(on)

	if on and agent != "assistant" and agent != "helper" and not erp.is_available():
		frappe.throw(_("This agent needs ERPNext."))
	if on and agent == "assistant":
		if not settings.enabled:
			frappe.throw(_("Connect a WhatsApp number in WhatsApp Settings first."))
		settings.auto_reply_enabled = 1
		settings.ai_enabled = 1
		if not ai.is_configured(settings):
			frappe.throw(
				_("Add the AI provider's API key and describe your business in WhatsApp Settings first.")
			)
	if on and agent == "sales":
		# Leads come from the qualification, so one cannot run without the other.
		settings.ai_qualify_leads = 1
	if not on and agent == "helper":
		settings.create_lead_for_prospects = 0

	settings.set(AGENTS[agent], on)
	settings.save()
	return overview()


@frappe.whitelist()
def reminder_preview() -> dict:
	"""Who the payments agent would message today. Sends nothing."""
	can_read()
	if not erp.is_available():
		return {"send": [], "skipped": []}
	frappe.has_permission("Sales Invoice", "read", throw=True)

	settings = frappe.get_cached_doc(SETTINGS)
	due = reminders.due_today(settings)

	def show(group):
		return {
			"customer": group["customer_name"],
			"number": group.get("number"),
			"reason": group.get("reason"),
			"total": fmt_money(group["total"], currency=group["currency"]),
			"invoices": [i["name"] for i in group["invoices"]],
		}

	limit = cint(settings.get("reminder_daily_limit")) or 50
	return {
		"on": bool(settings.get("payment_reminders_enabled")),
		"limit": limit,
		"send": [show(g) for g in due["send"]],
		"skipped": [show(g) for g in due["skipped"]],
		"example": reminders.render(due["send"][0], settings) if due["send"] else None,
	}


CONTACT_FIELDS = [
	"name",
	"contact_name",
	"push_name",
	"wa_id",
	"is_group",
	"last_message",
	"last_message_on",
	"unread_count",
	"needs_human",
	"lead_status",
	"lead_score",
	"intent",
	"ai_summary",
	"crm_stage",
	"lead",
	"draft_quotation",
	"ai_paused_until",
	"exclude_from_auto_reply",
	"opted_out",
	"blocked",
]


def shape(row) -> dict:
	row = frappe._dict(row)
	return {
		**row,
		"title": row.contact_name or row.push_name or row.wa_id,
		"paused": bool(row.ai_paused_until and get_datetime(row.ai_paused_until) > now_datetime()),
	}


@frappe.whitelist()
def conversations(
	search: str | None = None, view: str = "all", start: int | str = 0, limit: int | str = 30
) -> dict:
	"""Chats, newest first."""
	can_read()
	filters = {"blocked": 0, "last_message_on": ["is", "set"]}
	if view == "unread":
		filters["unread_count"] = [">", 0]
	elif view == "needs_human":
		filters["needs_human"] = 1

	or_filters = None
	if (search or "").strip():
		term = f"%{search.strip()}%"
		or_filters = [[field, "like", term] for field in ("contact_name", "push_name", "wa_id", "intent")]

	limit = min(cint(limit) or 30, 100)
	rows = frappe.get_list(
		CONTACT,
		filters=filters,
		or_filters=or_filters,
		fields=CONTACT_FIELDS,
		order_by="last_message_on desc",
		start=cint(start),
		limit=limit + 1,
	)
	return {"rows": [shape(r) for r in rows[:limit]], "more": len(rows) > limit, "unread": unread_total()}


def fetch_messages(contact: str, before: str | None = None, limit: int = 40) -> list[dict]:
	filters = {"contact": contact}
	if before:
		filters["creation"] = ["<", before]
	rows = frappe.get_all(
		MESSAGE,
		filters=filters,
		fields=[
			"name",
			"creation",
			"direction",
			"status",
			"message",
			"message_type",
			"media_filename",
			"agent",
			"generated_by_ai",
			"error_message",
			"reference_doctype",
			"reference_name",
		],
		order_by="creation desc",
		limit=limit,
	)
	return list(reversed(rows))


@frappe.whitelist()
def chat(contact: str, before: str | None = None) -> dict:
	"""One chat. Opening it marks it read."""
	can_read()
	doc = get_contact(contact)
	rows = fetch_messages(doc.name, before, 40)
	if not before and doc.unread_count and frappe.has_permission(MESSAGE, "create"):
		doc.db_set("unread_count", 0, update_modified=False)
	if doc.draft_quotation and frappe.db.get_value("Quotation", doc.draft_quotation, "docstatus") != 0:
		# Already sent or cancelled, so the next one is a new quotation.
		doc.draft_quotation = None
	return {
		"unread": unread_total(),
		"contact": shape({field: doc.get(field) for field in CONTACT_FIELDS}),
		"messages": rows,
		"more": len(rows) == 40,
		"can_reply": bool(frappe.has_permission(MESSAGE, "create")),
		"customer": erp.find_customer(doc) if erp.is_available() else None,
	}


@frappe.whitelist(methods=["POST"])
def reply(contact: str, message: str) -> dict:
	"""Staff answer from the CRM. The assistant then stays quiet for a while."""
	frappe.has_permission(MESSAGE, "create", throw=True)
	doc = get_contact(contact)
	if not (message or "").strip():
		frappe.throw(_("Write a message first."))

	account = frappe.db.get_value(
		MESSAGE, {"contact": doc.name, "direction": "Incoming"}, "account", order_by="creation desc"
	)
	settings = frappe.get_cached_doc(SETTINGS)
	if account and not any(r.enabled and r.account_name == account for r in settings.accounts):
		account = None

	# Pause first, so a customer message landing during the send is left to staff.
	# Committed, or other requests would not see it until the send is over.
	doc.pause(settings.pause_minutes())
	frappe.db.commit()
	try:
		send_message(
			to=f"{doc.wa_id}@g.us" if doc.is_group else doc.wa_id,
			message=message.strip(),
			account=account,
			agent="Staff",
		)
	except Exception as exc:
		# Keep the message marked Failed in the chat: the error undoes anything not committed.
		frappe.db.commit()
		if not isinstance(exc, frappe.ValidationError) or frappe.get_message_log():
			raise
		# The gateway's errors carry a reason but do not show it by themselves.
		frappe.throw(str(exc), title=_("Message not sent"))
	frappe.db.set_value(CONTACT, doc.name, {"needs_human": 0, "unread_count": 0}, update_modified=False)
	return chat(doc.name)


@frappe.whitelist(methods=["POST"])
def set_paused(contact: str, paused: int | str | bool) -> dict:
	"""Take a chat over from the assistant, or give it back."""
	frappe.has_permission(MESSAGE, "create", throw=True)
	doc = get_contact(contact)
	if cint(paused):
		doc.db_set("ai_paused_until", add_to_date(now_datetime(), days=30), update_modified=False)
	else:
		doc.db_set({"ai_paused_until": None, "needs_human": 0}, update_modified=False)
	return chat(doc.name)


@frappe.whitelist()
def pipeline() -> dict:
	"""Contacts by stage, with the value of their open quotation."""
	can_read()
	columns = []
	for stage in STAGES:
		rows = frappe.get_list(
			CONTACT,
			filters={"crm_stage": stage, "blocked": 0},
			fields=CONTACT_FIELDS,
			order_by="last_message_on desc",
			limit=50,
		)
		cards = [shape(row) for row in rows]
		add_quotation_totals(cards)
		columns.append(
			{
				"stage": stage,
				"label": _(stage),
				"count": frappe.db.count(CONTACT, {"crm_stage": stage, "blocked": 0}),
				"cards": cards,
			}
		)
	return {"columns": columns, "can_edit": bool(frappe.has_permission(MESSAGE, "create"))}


def add_quotation_totals(cards: list[dict]) -> None:
	names = [card["draft_quotation"] for card in cards if card.get("draft_quotation")]
	if not names or not erp.is_available() or not frappe.has_permission("Quotation", "read"):
		return
	totals = {
		row.name: fmt_money(row.grand_total, currency=row.currency)
		for row in frappe.get_all(
			"Quotation", filters={"name": ["in", names]}, fields=["name", "grand_total", "currency"]
		)
	}
	for card in cards:
		card["quotation_total"] = totals.get(card.get("draft_quotation"))


@frappe.whitelist(methods=["POST"])
def set_stage(contact: str, stage: str | None = None) -> dict:
	frappe.has_permission(MESSAGE, "create", throw=True)
	if stage and stage not in STAGES:
		frappe.throw(_("Unknown stage {0}.").format(stage))
	get_contact(contact).db_set("crm_stage", stage or None, update_modified=False)
	return {"contact": contact, "stage": stage}


@frappe.whitelist(methods=["POST"])
def start_quotation(contact: str) -> dict:
	"""Who a new Quotation for this chat should be addressed to."""
	if not erp.is_available():
		frappe.throw(_("Quotations need ERPNext."))
	frappe.has_permission("Quotation", "create", throw=True)
	doc = get_contact(contact)

	if doc.draft_quotation and frappe.db.get_value("Quotation", doc.draft_quotation, "docstatus") == 0:
		return {"open": doc.draft_quotation}

	from whatsapp.services import quotation

	if not (erp.find_customer(doc) or doc.lead):
		frappe.has_permission("Lead", "create", throw=True)
	party_type, party = quotation.party_for(doc, frappe.get_cached_doc(SETTINGS))
	return {"quotation_to": party_type, "party_name": party}
