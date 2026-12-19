import frappe
from frappe.utils import add_days, now_datetime


def execute():
	"""Codes used to be stored in clear and kept for ever. A live code without a hash cannot be
	checked any more, so it expires; its owner asks for a new one."""
	frappe.db.sql("update `tabOTP` set status = 'Expired' where status = 'Valid' and ifnull(code_hash, '') = ''")
	frappe.db.sql("update `tabOTP` set otp_code = NULL where ifnull(otp_code, '') != ''")
	frappe.db.delete("Version", {"ref_doctype": "OTP"})
	frappe.db.delete("OTP", {"creation": ["<", add_days(now_datetime(), -7)]})
