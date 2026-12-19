import frappe
from frappe.utils import add_days, now_datetime

from ghost.otp_guard import code_hash


def execute():
	"""Codes used to be stored in clear and kept for ever. A live code is hashed where it stands, so
	a guest signing in while this runs keeps their code; a live row with no code at all expires.
	Then the clear column is emptied."""
	live = frappe.db.sql(
		"""select name, otp_code from `tabOTP`
		where status = 'Valid' and ifnull(code_hash, '') = '' and ifnull(otp_code, '') != ''""",
		as_dict=True,
	)
	for row in live:
		frappe.db.set_value("OTP", row.name, "code_hash", code_hash(row.name, row.otp_code), update_modified=False)
	frappe.db.sql("update `tabOTP` set status = 'Expired' where status = 'Valid' and ifnull(code_hash, '') = ''")
	frappe.db.sql("update `tabOTP` set otp_code = NULL where ifnull(otp_code, '') != ''")
	frappe.db.delete("Version", {"ref_doctype": "OTP"})
	frappe.db.delete("OTP", {"creation": ["<", add_days(now_datetime(), -7)]})
