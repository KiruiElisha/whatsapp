"""WhatsApp CRM: live answers, draft quotations, staff takeover, reminders and the screen's endpoints.

The gateway and the AI provider are faked at the HTTP layer; everything else is real.
"""

import json
import unittest
from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

try:
	from frappe.tests import IntegrationTestCase as TestCase
except ImportError:
	from frappe.tests.utils import FrappeTestCase as TestCase

from whatsapp.api import crm, webhook
from whatsapp.services import erp, quotation, reminders

HAS_ERPNEXT = "erpnext" in frappe.get_installed_apps()
PHONE = "254711000111"


class Response:
	status_code = 200
	text = ""

	def __init__(self, body):
		self.body = body

	def json(self):
		return self.body


class World:
	"""The two outside services, recording what they were asked."""

	def __init__(self):
		self.sent = []
		self.prompts = []
		self.answer = {}
		self.fail_send = False

	def gateway(self, method, url, json=None, params=None, headers=None, timeout=None):
		if self.fail_send:
			raise frappe.ValidationError("number is not connected")
		self.sent.append(json)
		return Response({"ok": True, "message_id": f"OUT{frappe.generate_hash(length=8)}"})

	def model(self, url, json=None, headers=None, timeout=None, **kwargs):
		self.prompts.append(json)
		answer = {
			"reply": "Sure.",
			"lead_status": "Casual",
			"lead_score": 5,
			"intent": "Greeting",
			"summary": "Says hello.",
			"needs_human": False,
			"quote_items": [],
			**self.answer,
		}
		text = frappe.as_json(answer)
		return Response({"candidates": [{"content": {"parts": [{"text": text}]}}]})


def incoming(text, phone=PHONE, message_id=None, from_me=False):
	return {
		"event": "message",
		"session": "test-main",
		"at": "2026-12-31T09:00:00Z",
		"message": {
			"message_id": message_id or frappe.generate_hash(length=12),
			"chat_id": f"{phone}@s.whatsapp.net",
			"from_me": from_me,
			"wa_id": phone,
			"push_name": "Jane",
			"message_type": "text",
			"text": text,
		},
	}


class CRMTestCase(TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		for doctype in ("WhatsApp Chat Message", "WhatsApp Contact"):
			frappe.db.delete(doctype)
		frappe.db.set_value("WhatsApp Auto Reply", {"enabled": 1}, "enabled", 0)
		frappe.clear_cache(doctype="WhatsApp Auto Reply")
		settings = frappe.get_doc("WhatsApp Settings")
		settings.update(
			{
				"enabled": 1,
				"provider": "Nergaa WhatsApp",
				"nergaa_base_url": "https://wa.test",
				"nergaa_api_key": "key-123",
				"default_country_code": "254",
				"assume_local_numbers": 1,
				"auto_reply_enabled": 1,
				"ai_enabled": 1,
				"ai_reply_when_no_rule_matches": 1,
				"ai_provider": "Google Gemini",
				"ai_api_key": "k",
				"business_context": "We sell stationery in Nairobi.",
				"ai_qualify_leads": 1,
				"ai_escalate_to_human": 1,
				"create_lead_for_prospects": 0,
				"draft_quotations": 0,
				"erp_data_enabled": 1,
				"erp_show_stock": 1,
				"erp_share_account": 0,
				"staff_pause_minutes": 60,
				"payment_reminders_enabled": 1,
				"reminder_days": "1,7,14",
				"reminder_daily_limit": 50,
				"reminder_message": reminders.DEFAULT_MESSAGE,
				"log_incoming": 1,
				"log_outgoing": 1,
				"restrict_business_hours": 0,
			}
		)
		settings.set("excluded_numbers", [])
		settings.set(
			"accounts",
			[
				{
					"account_name": "Main",
					"instance_id": "test-main",
					"enabled": 1,
					"is_default": 1,
					"phone_number": "254700000001",
				}
			],
		)
		settings.save()
		self.world = World()
		for target, fake in (
			("whatsapp.api.nergaa.requests.request", self.world.gateway),
			("whatsapp.services.ai.requests.post", self.world.model),
		):
			patcher = patch(target, side_effect=fake)
			patcher.start()
			self.addCleanup(patcher.stop)

	def receive(self, *args, **kwargs):
		return webhook.handle(incoming(*args, **kwargs), frappe.get_cached_doc("WhatsApp Settings"))

	def contact(self, phone=PHONE):
		return frappe.get_doc("WhatsApp Contact", {"wa_id": phone})


class TestConversation(CRMTestCase):
	def test_reply_is_logged_and_chat_is_unread(self):
		self.receive("hello")
		self.assertEqual(len(self.world.sent), 1)
		contact = self.contact()
		self.assertEqual((contact.unread_count, contact.intent), (1, "Greeting"))
		out = frappe.get_last_doc("WhatsApp Chat Message", {"direction": "Outgoing"})
		self.assertEqual((out.agent, out.status, out.generated_by_ai), ("Customer Assistant", "Sent", 1))
		self.assertEqual(crm.overview()["agents"]["assistant"]["replies"], 1)
		self.assertEqual(crm.overview()["latest"]["title"], "Jane")

	def test_retried_delivery_is_answered_once(self):
		self.receive("hello", message_id="SAME1")
		self.receive("hello", message_id="SAME1")
		self.assertEqual(len(self.world.sent), 1)
		self.assertEqual(self.contact().incoming_count, 1)

	def test_staff_reply_pauses_the_assistant(self):
		self.receive("hello")
		chat = crm.reply(self.contact().name, "Hi Jane, this is Peter.")
		self.assertTrue(chat["contact"]["paused"])
		self.assertEqual(chat["contact"]["unread_count"], 0)
		self.receive("thanks Peter")
		self.assertEqual(len(self.world.sent), 2)

		crm.set_paused(self.contact().name, 0)
		self.receive("one more thing")
		self.assertEqual(len(self.world.sent), 3)

	def test_staff_typing_on_the_phone_pauses_too(self):
		self.receive("hello")
		self.assertEqual(self.receive("I'll call you now", from_me=True)["handled"], "staff message")
		self.assertTrue(self.contact().is_paused())
		self.assertEqual(
			frappe.get_last_doc("WhatsApp Chat Message", {"agent": "Staff"}).message, "I'll call you now"
		)

	def test_echo_of_our_own_send_does_not_pause(self):
		self.receive("hello")
		self.assertEqual(self.receive("Sure.", from_me=True)["status"], "ignored")
		self.assertFalse(self.contact().is_paused())

	def test_handover_pauses_and_flags(self):
		self.world.answer = {"needs_human": True, "intent": "Complaint"}
		self.receive("this is terrible, I want a refund")
		self.receive("hello??")
		self.assertEqual(len(self.world.sent), 1)
		self.assertEqual(crm.conversations(view="needs_human")["rows"][0]["wa_id"], PHONE)

	def test_failed_send_is_reported_and_kept(self):
		self.receive("hello")
		self.world.fail_send = True
		with self.assertRaises(frappe.ValidationError):
			crm.reply(self.contact().name, "Are you there?")
		# What the request handler does after an error.
		frappe.db.rollback()
		failed = frappe.get_last_doc("WhatsApp Chat Message", {"agent": "Staff"})
		self.assertEqual((failed.status, failed.message), ("Failed", "Are you there?"))

	def test_staff_reply_while_the_ai_is_thinking_wins(self):
		self.receive("hello")
		frappe.db.set_single_value(
			"WhatsApp Settings", {"send_fallback_reply": 1, "fallback_reply": "We will be in touch."}
		)
		frappe.clear_document_cache("WhatsApp Settings", "WhatsApp Settings")
		self.addCleanup(frappe.db.set_single_value, "WhatsApp Settings", "send_fallback_reply", 0)
		model = self.world.model

		def slow(*args, **kwargs):
			crm.reply(self.contact().name, "Peter here.")
			return model(*args, **kwargs)

		with patch("whatsapp.services.ai.requests.post", side_effect=slow):
			self.assertFalse(self.receive("are you open?")["auto_reply"])
		self.assertEqual(len(self.world.sent), 2)
		self.assertIn("Peter here.", json.dumps(self.world.sent[-1]))

	def test_receipts_and_reactions_are_not_staff(self):
		def own(event, content):
			return {
				"instance_id": "test-main",
				"data": {
					"event": event,
					"message": {
						"key": {
							"remoteJid": f"{PHONE}@s.whatsapp.net",
							"fromMe": True,
							"id": frappe.generate_hash(length=8),
						},
						"message": content,
					},
				},
			}

		self.receive("hello")
		settings = frappe.get_cached_doc("WhatsApp Settings")
		for payload in (
			own("message.ack", {}),
			own("messages.upsert", {}),
			own("messages.upsert", {"reactionMessage": {"text": "ok"}}),
			own("messages.update", {"conversation": "x"}),
		):
			self.assertEqual(webhook.handle(payload, settings)["status"], "ignored")
		self.assertFalse(self.contact().is_paused())
		webhook.handle(own("messages.upsert", {"imageMessage": {"url": "https://x.test/a.jpg"}}), settings)
		self.assertTrue(self.contact().is_paused())

	def test_message_is_remembered_longer_once_saved(self):
		parsed = {"message_id": frappe.generate_hash(length=12)}
		self.assertFalse(webhook.is_duplicate(parsed))
		self.assertTrue(webhook.is_duplicate(parsed))
		key = webhook.seen_key(parsed["message_id"])
		self.assertLessEqual(frappe.cache.ttl(key), webhook.CLAIM_SECONDS)
		webhook.mark_seen(parsed)
		self.assertGreater(frappe.cache.ttl(key), webhook.CLAIM_SECONDS)

	def test_pipeline(self):
		self.world.answer = {"lead_status": "Prospect", "lead_score": 80, "intent": "Wants paper"}
		self.receive("how much is paper")
		columns = {c["stage"]: c for c in crm.pipeline()["columns"]}
		self.assertEqual(columns["New"]["count"], 1)
		crm.set_stage(self.contact().name, "Won")
		self.receive("thanks")
		self.assertEqual(self.contact().crm_stage, "Won")
		self.assertRaises(frappe.ValidationError, crm.set_stage, self.contact().name, "Bogus")

	def test_search_and_older_messages(self):
		for i in range(45):
			frappe.get_doc(
				{
					"doctype": "WhatsApp Chat Message",
					"direction": "Incoming",
					"status": "Received",
					"contact": self.make_contact().name,
					"message": f"m{i}",
				}
			).insert()
		chat = crm.chat(self.contact().name)
		self.assertTrue(chat["more"])
		older = crm.chat(self.contact().name, before=str(chat["messages"][0]["creation"]))
		names = {m["name"] for m in chat["messages"]} | {m["name"] for m in older["messages"]}
		self.assertEqual(len(names), 45)

	def make_contact(self):
		from whatsapp.whatsapp.doctype.whatsapp_contact.whatsapp_contact import get_or_create

		return get_or_create(PHONE, "Jane")

	def test_agents_switch(self):
		crm.set_agent("assistant", 0)
		self.receive("hello")
		self.assertEqual(self.world.sent, [])
		self.assertTrue(crm.set_agent("assistant", 1)["agents"]["assistant"]["on"])
		self.assertRaises(frappe.ValidationError, crm.set_agent, "nope", 1)

	def test_strangers_are_kept_out(self):
		self.receive("hello")
		name = self.contact().name
		frappe.set_user("Guest")
		try:
			for call in (
				crm.overview,
				crm.conversations,
				crm.pipeline,
				lambda: crm.chat(name),
				lambda: crm.reply(name, "x"),
				lambda: crm.set_agent("assistant", 0),
				lambda: crm.set_stage(name, "Won"),
				lambda: crm.set_paused(name, 1),
				crm.reminder_preview,
			):
				self.assertRaises(frappe.PermissionError, call)
		finally:
			frappe.set_user("Administrator")


@unittest.skipUnless(HAS_ERPNEXT, "needs ERPNext")
class TestERPNext(CRMTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.company = frappe.defaults.get_global_default("company")
		cls.price_list = erp.price_list()
		for code, name, rate in (
			("CRM-A4", "Zeta A4 Paper Ream", 650),
			("CRM-INK", "Zeta Printer Ink", 2400),
		):
			if not frappe.db.exists("Item", code):
				frappe.get_doc(
					{
						"doctype": "Item",
						"item_code": code,
						"item_name": name,
						"stock_uom": "Nos",
						"item_group": frappe.db.get_value("Item Group", {"is_group": 0}),
						"is_stock_item": 0,
					}
				).insert()
				frappe.get_doc(
					{
						"doctype": "Item Price",
						"item_code": code,
						"price_list": cls.price_list,
						"price_list_rate": rate,
					}
				).insert()
		cls.customer = cls.make_customer("CRM Test Customer", "0711 000 111")

	@classmethod
	def make_customer(cls, name, mobile):
		if not frappe.db.exists("Customer", name):
			doc = frappe.get_doc(
				{"doctype": "Customer", "customer_name": name, "customer_type": "Company"}
			).insert()
			doc.db_set("mobile_no", mobile)
		return name

	def setUp(self):
		super().setUp()
		for invoice in frappe.get_all(
			"Sales Invoice", {"customer": ["like", "CRM Test%"], "docstatus": 1}, pluck="name"
		):
			frappe.get_doc("Sales Invoice", invoice).cancel()

	def make_invoice(self, overdue, customer=None):
		doc = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": self.company,
				"customer": customer or self.customer,
				"set_posting_time": 1,
				"posting_date": add_days(today(), -overdue - 5),
				"due_date": add_days(today(), -overdue),
				"items": [{"item_code": "CRM-A4", "qty": 2, "rate": 650}],
			}
		)
		doc.insert()
		doc.submit()
		return doc

	def prompt(self):
		return self.world.prompts[-1]["systemInstruction"]["parts"][0]["text"]

	def test_prompt_carries_only_the_asked_item_and_its_price(self):
		self.receive("Hi, how much are the Zeta A4 papers?")
		self.assertIn("[CRM-A4] Zeta A4 Paper Ream", self.prompt())
		self.assertIn("650", self.prompt())

	def test_customer_price_is_never_quoted_to_others(self):
		price = frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": "CRM-INK",
				"price_list": self.price_list,
				"customer": self.customer,
				"price_list_rate": 111,
			}
		).insert()
		self.addCleanup(price.delete)
		self.assertNotIn("111", erp.get_prices(["CRM-INK"])["CRM-INK"]["price"])

	def test_account_is_shared_only_when_allowed_and_only_with_its_owner(self):
		invoice = self.make_invoice(3)
		self.receive("what do I owe")
		self.assertNotIn(invoice.name, self.prompt())
		frappe.db.set_single_value("WhatsApp Settings", "erp_share_account", 1)
		frappe.clear_document_cache("WhatsApp Settings", "WhatsApp Settings")
		self.receive("what do I owe")
		self.assertIn(invoice.name, self.prompt())
		self.receive("what do I owe", phone="254722000222")
		self.assertNotIn(invoice.name, self.prompt())

	def test_quotation_is_drafted_then_updated_and_never_submitted(self):
		contact = self.receive("hello") and self.contact()
		offered = erp.find_items("zeta a4 paper")
		items = quotation.clean_items(
			[
				{"item_code": "CRM-A4", "qty": 20},
				{"item_code": "MADE-UP", "qty": 1},
				{"item_code": "CRM-A4", "qty": -1},
				"x",
			],
			offered,
		)
		self.assertEqual([(i["item_code"], i["qty"]) for i in items], [("CRM-A4", 20)])
		first = quotation.draft(contact.name, items)
		doc = frappe.get_doc("Quotation", first)
		self.assertEqual(
			(doc.docstatus, doc.quotation_to, doc.party_name, doc.net_total),
			(0, "Customer", self.customer, 13000),
		)
		items[0]["qty"] = 30
		self.assertEqual(quotation.draft(contact.name, items), first)
		self.assertEqual(frappe.db.get_value("Quotation", first, "net_total"), 19500)

	def test_quotation_for_a_stranger_makes_a_lead(self):
		self.receive("hello", phone="254733000333")
		name = quotation.draft(self.contact("254733000333").name, [{"item_code": "CRM-A4", "qty": 1}])
		self.assertEqual(frappe.db.get_value("Quotation", name, "quotation_to"), "Lead")

	def test_asking_for_a_quote_reaches_the_worker(self):
		crm.set_agent("sales", 1)
		frappe.db.set_single_value("WhatsApp Settings", "draft_quotations", 1)
		frappe.clear_document_cache("WhatsApp Settings", "WhatsApp Settings")
		self.world.answer = {
			"lead_status": "Prospect",
			"lead_score": 90,
			"quote_items": [{"item_code": "CRM-A4", "qty": 20}],
		}
		with patch("whatsapp.services.quotation.frappe.enqueue") as enqueue:
			self.receive("Do you have Zeta A4 paper?")
			self.receive("Send me a quote for 20")
		self.assertEqual(
			enqueue.call_args.kwargs["items"], [{"item_code": "CRM-A4", "qty": 20.0, "uom": "Nos"}]
		)
		self.assertTrue(self.contact().lead)

	def test_reminders_once_per_step_and_grouped(self):
		one, two = self.make_invoice(1), self.make_invoice(7)
		self.make_invoice(4)  # between steps
		self.make_invoice(60)  # past the last step
		silent = self.make_customer("CRM Test No Phone", None)
		self.make_invoice(1, silent)

		preview = crm.reminder_preview()
		mine = [g for g in preview["send"] if g["customer"] == self.customer]
		self.assertEqual(len(mine), 1)
		self.assertEqual(set(mine[0]["invoices"]), {one.name, two.name})
		self.assertIn("No mobile number", [g["reason"] for g in preview["skipped"]])
		self.assertEqual(self.world.sent, [])

		reminders.run(pause=False)
		self.assertEqual(len(self.world.sent), 1)
		self.assertIn("2,600", json.dumps(self.world.sent[0]))
		reminders.run(pause=False)
		self.assertEqual(len(self.world.sent), 1)
		stats = crm.overview()["agents"]["payments"]
		self.assertEqual((stats["sent"], stats["paid"]), (1, 0))

	def test_reminders_are_not_repeated_with_logging_off(self):
		self.make_invoice(1)
		frappe.db.set_single_value("WhatsApp Settings", "log_outgoing", 0)
		frappe.clear_document_cache("WhatsApp Settings", "WhatsApp Settings")
		reminders.run(pause=False)
		reminders.run(pause=False)
		self.assertEqual(len(self.world.sent), 1)

	def test_draft_keeps_what_staff_changed(self):
		self.receive("hello")
		contact = self.contact()
		name = quotation.draft(contact.name, [{"item_code": "CRM-A4", "qty": 20, "uom": "Nos"}])
		doc = frappe.get_doc("Quotation", name)
		doc.items[0].rate = 600
		doc.save()
		quotation.draft(contact.name, [{"item_code": "CRM-INK", "qty": 5, "uom": "Nos"}])
		quotation.draft(contact.name, [{"item_code": "CRM-A4", "qty": 30, "uom": "Nos"}])
		doc.reload()
		self.assertEqual(
			[(i.item_code, i.qty, i.rate) for i in doc.items], [("CRM-A4", 30, 600), ("CRM-INK", 5, 2400)]
		)

	def test_no_drafts_while_the_sales_agent_is_off(self):
		result = {"quote_items": [{"item_code": "CRM-A4", "qty": 1, "uom": "Nos"}]}
		with patch("whatsapp.services.quotation.frappe.enqueue") as enqueue:
			for sales in (0, 1):
				settings = frappe._dict(create_lead_for_prospects=sales, draft_quotations=1)
				self.assertEqual(quotation.queue(frappe._dict(name="x"), result, settings), bool(sales))
		self.assertEqual(enqueue.call_count, 1)

	def test_failed_reminder_is_tried_again(self):
		self.make_invoice(1)
		self.world.fail_send = True
		self.assertEqual(reminders.run(pause=False), {"sent": 0, "failed": 1})
		self.world.fail_send = False
		self.assertEqual(reminders.run(pause=False)["sent"], 1)

	def test_reminders_respect_off_opt_out_and_exclusions(self):
		self.make_invoice(1)
		self.receive("hello")
		self.contact().db_set("opted_out", 1)
		self.world.sent.clear()
		self.assertEqual(reminders.run(pause=False)["sent"], 0)
		self.contact().db_set("opted_out", 0)
		crm.set_agent("payments", 0)
		self.assertEqual(reminders.run(pause=False)["sent"], 0)
		self.assertEqual(self.world.sent, [])

	def test_reminders_follow_business_hours(self):
		settings = frappe.get_doc("WhatsApp Settings")
		self.assertEqual(reminders.send_hour(settings), 9)
		settings.update({"restrict_business_hours": 1, "working_days": ""})
		for start, end, hour in (
			("08:00:00", "17:00:00", 9),
			("10:30:00", "17:00:00", 11),
			("05:00:00", "08:00:00", 8),
		):
			settings.update({"business_hours_start": start, "business_hours_end": end})
			self.assertEqual(reminders.send_hour(settings), hour)

	def test_steps(self):
		self.assertEqual(
			[reminders.current_step(d, [1, 7, 14]) for d in (0, 1, 3, 4, 7, 9, 10, 16, 17)],
			[None, 1, 1, None, 7, 7, None, 14, None],
		)
