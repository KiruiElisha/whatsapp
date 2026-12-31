"""What the assistant may know from ERPNext: prices, stock, and the customer's own account.

Every lookup is read only and quietly returns nothing when ERPNext is missing,
so an answer is never blocked by it. Cost prices and other customers' data are
never read here.
"""

import re

import frappe
from frappe.utils import cint, flt, fmt_money, formatdate, today

MAX_ITEMS = 8
MAX_TOKENS = 12

STOPWORDS = set(
	"""a about all also am and any are ask available can cost could delivery do does for from get give good
	have hello help here hey how hujambo i in is it kindly like looking many me much my need of offer okay on one
	or order please price prices quotation quote send sell share some stock thank thanks that the them there these
	this to today tomorrow want was we what when where which will with would you your
	bei gani habari iko mambo mimi naomba nataka ngapi niaje sasa una unauza tafadhali kiasi na ya wa za""".split()
)


def is_available() -> bool:
	return "erpnext" in frappe.get_installed_apps()


def tokens(text: str) -> list[str]:
	found = []
	for word in re.findall(r"[^\W_]+(?:[-./][^\W_]+)*", (text or "").lower()):
		if word in STOPWORDS or len(word) < 2 or (word.isdigit() and len(word) < 3):
			continue
		# "reams" should find "Ream".
		if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
			word = word[:-1]
		if word not in found:
			found.append(word)
	return found[:MAX_TOKENS]


def price_list() -> str | None:
	return frappe.db.get_single_value("Selling Settings", "selling_price_list") or frappe.db.get_value(
		"Price List", {"selling": 1, "enabled": 1}, "name"
	)


def find_items(text: str) -> list[dict]:
	"""Items matching what the customer wrote, best match first, with price and stock."""
	words = tokens(text)
	if not words or not is_available():
		return []

	or_filters = []
	for word in words:
		like = "%" + word.replace("\\", "").replace("%", "").replace("_", r"\_") + "%"
		or_filters += [["item_name", "like", like], ["item_code", "like", like]]

	rows = frappe.get_all(
		"Item",
		filters={"disabled": 0, "is_sales_item": 1, "has_variants": 0},
		or_filters=or_filters,
		fields=["name", "item_name", "stock_uom", "is_stock_item"],
		limit=300,
	)

	def score(row) -> tuple:
		name = f"{row.item_name} {row.name}".lower()
		return (sum(word in name for word in words), -len(row.item_name or ""))

	rows = sorted(rows, key=score, reverse=True)[:MAX_ITEMS]
	if not rows:
		return []

	# Keep only the best matches: "A4 paper" should not drag in every other paper.
	best = score(rows[0])[0]
	rows = [row for row in rows if score(row)[0] >= max(1, best - 1)]
	codes = [row.name for row in rows]
	prices = get_prices(codes)
	stock = get_stock([row.name for row in rows if row.is_stock_item])

	return [
		{
			"item_code": row.name,
			"item_name": row.item_name,
			"uom": (prices.get(row.name) or {}).get("uom") or row.stock_uom,
			"stock_uom": row.stock_uom,
			"price": (prices.get(row.name) or {}).get("price"),
			"stock": stock.get(row.name, 0.0) if row.is_stock_item else None,
		}
		for row in rows
	]


def get_prices(codes: list[str]) -> dict:
	plist = price_list()
	if not plist or not codes:
		return {}

	rows = frappe.get_all(
		"Item Price",
		filters={"item_code": ["in", codes], "price_list": plist, "selling": 1},
		fields=[
			"item_code",
			"price_list_rate",
			"currency",
			"uom",
			"valid_from",
			"valid_upto",
			"customer",
			"batch_no",
		],
		order_by="valid_from asc, modified asc",
	)
	now = frappe.utils.getdate(today())
	prices = {}
	for row in rows:
		# A price agreed with one customer, or for one batch, is not for everyone.
		if row.customer or row.batch_no:
			continue
		if (row.valid_from and row.valid_from > now) or (row.valid_upto and row.valid_upto < now):
			continue
		prices[row.item_code] = {
			"price": fmt_money(row.price_list_rate, currency=row.currency),
			"uom": row.uom,
		}
	return prices


def get_stock(codes: list[str]) -> dict:
	"""Free to sell: on hand less what is already reserved."""
	if not codes:
		return {}
	free: dict[str, float] = {}
	for row in frappe.get_all(
		"Bin", filters={"item_code": ["in", codes]}, fields=["item_code", "actual_qty", "reserved_qty"]
	):
		free[row.item_code] = free.get(row.item_code, 0) + flt(row.actual_qty) - flt(row.reserved_qty)
	return {code: max(0.0, qty) for code, qty in free.items()}


def find_customer(contact) -> str | None:
	"""The Customer behind a WhatsApp number, only when there is exactly one."""
	if contact.get("reference_doctype") == "Customer" and contact.get("reference_name"):
		return contact.reference_name

	digits = re.sub(r"\D", "", contact.get("wa_id") or "")
	if contact.get("is_group") or len(digits) < 9 or not is_available():
		return None
	tail = "%" + digits[-9:]

	clean = "replace(replace(replace(replace({0}, '+', ''), ' ', ''), '-', ''), '.', '')"
	customers = set(
		frappe.db.sql_list(
			f"select name from `tabCustomer` where disabled = 0 and {clean.format('mobile_no')} like %s", tail
		)
	)
	customers.update(
		frappe.db.sql_list(
			f"""select distinct dl.link_name from `tabContact Phone` cp
			join `tabDynamic Link` dl on dl.parenttype = 'Contact' and dl.parent = cp.parent
			where dl.link_doctype = 'Customer' and {clean.format("cp.phone")} like %s""",
			tail,
		)
	)
	return customers.pop() if len(customers) == 1 else None


def account_lines(customer: str) -> list[str]:
	lines = []
	for order in frappe.get_all(
		"Sales Order",
		filters={"customer": customer, "docstatus": 1, "status": ["not in", ["Closed", "Completed"]]},
		fields=["name", "status", "delivery_date"],
		order_by="transaction_date desc",
		limit=5,
	):
		due = f", delivery date {formatdate(order.delivery_date)}" if order.delivery_date else ""
		lines.append(f"- Order {order.name}: {order.status}{due}")

	for invoice in frappe.get_all(
		"Sales Invoice",
		filters={"customer": customer, "docstatus": 1, "outstanding_amount": [">", 0], "is_return": 0},
		fields=["name", "outstanding_amount", "due_date", "party_account_currency"],
		order_by="due_date asc",
		limit=5,
	):
		amount = fmt_money(invoice.outstanding_amount, currency=invoice.party_account_currency)
		lines.append(f"- Invoice {invoice.name}: {amount} unpaid, due {formatdate(invoice.due_date)}")
	return lines


def build_context(contact, text: str, settings) -> tuple[str, list[dict]]:
	"""The ERPNext section of the prompt, and the items it lists. Never blocks a reply."""
	if not cint(settings.get("erp_data_enabled")):
		return "", []

	try:
		return _build_context(contact, text, settings)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "WhatsApp ERPNext lookup failed")
		return "", []


def _build_context(contact, text: str, settings) -> tuple[str, list[dict]]:
	items = find_items(text)
	parts = []

	if items:
		parts.append(
			"Items that may match what the customer asked, live from our system. "
			"These prices and quantities are correct now; use them over anything said earlier in the chat."
		)
		for item in items:
			line = f"- [{item['item_code']}] {item['item_name']}: "
			line += (
				f"{item['price']} per {item['uom']}" if item["price"] else "no price on file, offer to check"
			)
			if item["stock"] is not None:
				if item["stock"] <= 0:
					line += ", out of stock"
				elif cint(settings.get("erp_show_stock")):
					line += f", {item['stock']:g} {item['stock_uom']} in stock"
				else:
					line += ", in stock"
			parts.append(line)

	if cint(settings.get("erp_share_account")) and contact.get("name"):
		customer = find_customer(contact)
		lines = account_lines(customer) if customer else []
		if lines:
			parts.append("This customer's own open orders and unpaid invoices:")
			parts += lines

	return "\n".join(parts), items
