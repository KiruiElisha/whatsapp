"""Payments agent: remind customers about overdue Sales Invoices.

Each invoice is reminded once per step (1, 7 and 14 days overdue by default).
A customer gets one message covering all their invoices due a reminder that day.
Invoices already past the last step are left alone, so switching this on never
messages the whole back catalogue.
"""

import datetime
import random
import time

import frappe
from frappe import _
from frappe.utils import add_days, cint, date_diff, flt, fmt_money, formatdate, getdate, now_datetime, today

from whatsapp.services import erp
from whatsapp.services.messaging import send_message
from whatsapp.utils.phone import normalize

AGENT = "Payments Agent"

# A step still counts for this many days, so a missed run is caught up.
GRACE_DAYS = 2

# Reminders go out at this hour, or the nearest one inside business hours.
PREFERRED_HOUR = 9

DEFAULT_MESSAGE = """Hello {{ customer_name }}, a friendly reminder that {{ total }} is overdue:
{% for i in invoices %}- {{ i.name }}: {{ i.amount }}, due {{ i.due_date }}
{% endfor %}If you have already paid, thank you, and please send us the payment reference."""


def send_hour(settings) -> int | None:
	"""The one hour of today in which reminders go out; None on a closed day."""
	hours = [*range(PREFERRED_HOUR, 24), *range(PREFERRED_HOUR - 1, -1, -1)]
	day = getdate(today())
	return next(
		(
			h
			for h in hours
			if settings.is_within_business_hours(datetime.datetime.combine(day, datetime.time(h)))
		),
		None,
	)


def daily() -> None:
	"""Scheduler entry point, called every hour."""
	settings = frappe.get_cached_doc("WhatsApp Settings")
	if not (settings.enabled and cint(settings.get("payment_reminders_enabled")) and erp.is_available()):
		return
	if now_datetime().hour != send_hour(settings):
		return
	frappe.enqueue(
		"whatsapp.services.reminders.run",
		queue="long",
		timeout=3000,
		job_id="whatsapp-payment-reminders",
		deduplicate=True,
	)


def steps(settings) -> list[int]:
	days = {
		cint(part)
		for part in str(settings.get("reminder_days") or "1,7,14").split(",")
		if part.strip().isdigit()
	}
	return sorted(day for day in days if day > 0)


def current_step(days_overdue: int, schedule: list[int]) -> int | None:
	return next((step for step in reversed(schedule) if step <= days_overdue <= step + GRACE_DAYS), None)


def due_today(settings) -> dict:
	"""Who would be messaged now, and who is skipped and why."""
	schedule = steps(settings)
	if not (schedule and erp.is_available()):
		return {"send": [], "skipped": []}

	now = getdate(today())
	invoices = frappe.get_all(
		"Sales Invoice",
		filters={
			"docstatus": 1,
			"is_return": 0,
			"outstanding_amount": [">", 0],
			"due_date": [
				"between",
				[add_days(now, -(schedule[-1] + GRACE_DAYS)), add_days(now, -schedule[0])],
			],
		},
		fields=[
			"name",
			"customer",
			"customer_name",
			"due_date",
			"outstanding_amount",
			"party_account_currency as currency",
		],
		order_by="due_date asc",
	)

	# One message per customer and currency.
	groups: dict[tuple, dict] = {}
	for row in invoices:
		step = current_step(date_diff(now, row.due_date), schedule)
		if not step or already_sent(row.name, step):
			continue
		group = groups.setdefault(
			(row.customer, row.currency),
			{
				"customer": row.customer,
				"customer_name": row.customer_name,
				"currency": row.currency,
				"invoices": [],
			},
		)
		group["invoices"].append({**row, "step": step})

	send, skipped = [], []
	for group in groups.values():
		number, reason = reachable_number(group["invoices"][0]["name"], settings)
		group["total"] = sum(flt(i["outstanding_amount"]) for i in group["invoices"])
		if reason:
			skipped.append({**group, "reason": reason})
		else:
			send.append({**group, "number": number})
	return {"send": send, "skipped": skipped}


def key(invoice: str, step: int) -> str:
	return f"|{invoice}:{step}|"


def already_sent(invoice: str, step: int) -> bool:
	return bool(
		frappe.db.sql(
			"""select name from `tabWhatsApp Chat Message`
			where agent = %s and status != 'Failed' and instr(agent_key, %s) > 0 limit 1""",
			(AGENT, key(invoice, step)),
		)
	)


def reachable_number(invoice: str, settings) -> tuple[str | None, str | None]:
	from whatsapp.api.send import document_number

	raw = document_number(frappe.get_doc("Sales Invoice", invoice))
	if not raw:
		return None, _("No mobile number")
	try:
		number = normalize(raw, settings=settings)
	except frappe.ValidationError:
		frappe.clear_messages()
		return None, _("The mobile number is not usable")

	if settings.is_excluded(number):
		return None, _("On the excluded numbers list")
	contact = frappe.db.get_value(
		"WhatsApp Contact",
		{"wa_id": number},
		["opted_out", "blocked", "exclude_from_auto_reply"],
		as_dict=True,
	)
	if contact and contact.opted_out:
		return None, _("Opted out of messages")
	if contact and (contact.blocked or contact.exclude_from_auto_reply):
		return None, _("Automatic messages are off for this contact")
	return number, None


def render(group: dict, settings) -> str:
	return frappe.render_template(
		settings.get("reminder_message") or DEFAULT_MESSAGE,
		{
			"customer_name": group["customer_name"],
			"total": fmt_money(group["total"], currency=group["currency"]),
			"invoices": [
				{
					"name": i["name"],
					"amount": fmt_money(i["outstanding_amount"], currency=i["currency"]),
					"due_date": formatdate(i["due_date"]),
				}
				for i in group["invoices"]
			],
		},
	).strip()


def run(pause: bool = True) -> dict:
	"""Send today's reminders. One failure never stops the rest."""
	settings = frappe.get_cached_doc("WhatsApp Settings")
	if not (settings.enabled and cint(settings.get("payment_reminders_enabled"))):
		return {"sent": 0, "failed": 0}
	if not settings.is_within_business_hours():
		return {"sent": 0, "failed": 0}

	limit = cint(settings.get("reminder_daily_limit")) or 50
	sent = failed = 0
	for group in due_today(settings)["send"][:limit]:
		if pause and (sent or failed):
			# A burst of identical-looking messages is how numbers get banned.
			time.sleep(random.uniform(4, 12))
		try:
			send_message(
				to=group["number"],
				message=render(group, settings),
				reference_doctype="Sales Invoice",
				reference_name=group["invoices"][0]["name"],
				agent=AGENT,
				agent_key="".join(key(i["name"], i["step"]) for i in group["invoices"]),
			)
			sent += 1
		except Exception:
			# send_message has already logged the reason against the message.
			failed += 1
			frappe.clear_messages()
			if failed >= 3 and not sent:
				frappe.db.commit()
				break
		frappe.db.commit()
	return {"sent": sent, "failed": failed}
