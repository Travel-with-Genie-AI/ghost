from email.header import decode_header, make_header
from email.parser import HeaderParser
from email.utils import parseaddr

import frappe


def execute():
	"""Sent code emails stay in the Email Queue, code and all, until Frappe clears it after a month.
	Delete the ones already sent. A row counts only if it was sent from the Ghost Settings email
	account and its Subject header is exactly the Ghost Settings template's subject. A subject with
	template tags cannot be matched exactly, so then nothing is deleted. New code emails are emptied
	as soon as they are sent (sender.py)."""
	account = frappe.db.get_single_value("Ghost Settings", "email_account")
	template = frappe.db.get_single_value("Ghost Settings", "email_template")
	if not account or not template:
		return
	sender = (frappe.db.get_value("Email Account", account, "email_id") or "").strip().lower()
	subject = (frappe.db.get_value("Email Template", template, "subject") or "").strip()
	if not sender or not subject or "{" in subject:
		return

	like = "%" + subject.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
	rows = frappe.db.sql(
		"select name, sender, message from `tabEmail Queue` where status = 'Sent' and message like %s",
		(like,),
		as_dict=True,
	)
	names = [
		row.name
		for row in rows
		if parseaddr(row.sender or "")[1].strip().lower() == sender and _subject(row.message) == subject
	]
	for i in range(0, len(names), 500):
		chunk = names[i : i + 500]
		frappe.db.delete("Email Queue Recipient", {"parent": ["in", chunk]})
		frappe.db.delete("Email Queue", {"name": ["in", chunk]})


def _subject(message):
	value = HeaderParser().parsestr(message or "").get("Subject") or ""
	return str(make_header(decode_header(value))).strip()
