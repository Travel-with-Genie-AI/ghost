# Copyright (c) 2025, OTP Generation and contributors
# For license information, please see license.txt

import secrets
import string

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from ghost import otp_guard
from ghost.sender import send_otp


class OTP(Document):
	def validate(self):
		if not self.expiry:
			self.set_expiry()
		self.check_expiry()

	def after_insert(self):
		self.expire_all_otps()

	def set_expiry(self):
		settings = frappe.get_single("Ghost Settings")
		expiry_minutes = settings.expiry_time_minutes or 10
		self.expiry = add_to_date(now_datetime(), minutes=expiry_minutes)

	def check_expiry(self):
		expiry_datetime = get_datetime(self.expiry)
		if expiry_datetime and get_datetime(now_datetime()) > expiry_datetime:
			self.status = "Expired"

	def expire_all_otps(self):
		filters = {
			"status": "Valid",
			"name": ["!=", self.name],
		}
		if self.email:
			filters["email"] = self.email
		if self.phone:
			filters["phone"] = self.phone

		otps = frappe.get_all("OTP", filters=filters)

		for otp in otps:
			frappe.db.set_value("OTP", otp.name, "status", "Expired")


def _is_sandboxed(settings, email=None):
	"""True if this OTP request should get the fixed Sandbox OTP instead of
	a real one.

	Two independent triggers:
	- Global ``sandbox_mode`` is on: ALL traffic on this site gets the fixed
	  OTP. Use only in dev/QA environments where no real users are present.
	- ``sandbox_email_domain`` is set and ``email`` ends with it: ONLY that
	  domain's traffic gets the fixed OTP. Safe to enable alongside real
	  production traffic, since real users' emails won't match it. Intended
	  for load/QA testing against a live site without disrupting real OTP
	  delivery.

	Neither counts unless site config has ``ghost_otp_sandbox: 1``.
	"""
	if not otp_guard.sandbox_allowed():
		return False
	if getattr(settings, "sandbox_mode", 0):
		return True
	domain = (getattr(settings, "sandbox_email_domain", None) or "").strip().lstrip("@").lower()
	if domain and email and email.strip().lower().endswith("@" + domain):
		return True
	return False


def generate(email=None, phone=None, purpose=None, user=None, send=True):
	# The row records who asked, never who the caller claims to be: `user` is ignored.
	user = frappe.session.user if frappe.session.user not in ("Guest", "Administrator") else None
	settings = frappe.get_single("Ghost Settings")
	delivery_method = settings.otp_delivery_type or "Email"

	# ── Sandbox short-circuit ────────────────────────────────────────────────
	# Bypass real OTP generation and delivery for sandboxed requests (see
	# _is_sandboxed above for the two independent triggers). Return the
	# fixed code immediately – no DB record, no email/SMS.
	if _is_sandboxed(settings, email):
		sandbox_otp = getattr(settings, "sandbox_otp", None) or "000141"
		frappe.logger().debug("Ghost: sandbox short-circuit active – returning fixed OTP")
		return {
			"otp_code": sandbox_otp,
			"name": None,
			"sent": False,
			"send_results": [],
			"sandbox": True,
		}
	# ─────────────────────────────────────────────────────────────────────────

	if delivery_method in ["Email", "Both"] and not email:
		frappe.throw(_(f"Email is required for {delivery_method} delivery method"))
	if delivery_method in ["SMS", "Both"] and not phone:
		frappe.throw(_(f"Phone is required for {delivery_method} delivery method"))
	if not purpose:
		purpose = "Login"

	otp_length = settings.otp_length or 6
	otp_code_type = settings.otp_code_type or "Numeric"

	if otp_code_type == "Numeric":
		otp_code = str(secrets.randbelow(10**otp_length)).zfill(otp_length)
	else:
		characters = string.ascii_lowercase + string.digits
		otp_code = "".join(secrets.choice(characters) for _ in range(otp_length))

	address, who = email or phone, otp_guard.asker()
	with otp_guard.send_lock(address):
		otp_guard.check_send_allowed(email=email, phone=phone, max_sends=settings.max_otp_attempts, who=who)
		# The code itself is never stored: only a keyed hash of it, which needs the row's name.
		# Saving the row also expires every older live code for the address (after_insert).
		otp_doc = frappe.get_doc(
			{
				"doctype": "OTP",
				"email": email,
				"phone": phone,
				"purpose": purpose,
				"user": user,
				"delivery_method": delivery_method,
				"status": "Valid",
			}
		)
		otp_doc.insert(ignore_permissions=True)
		frappe.db.set_value(
			"OTP", otp_doc.name, "code_hash", otp_guard.code_hash(otp_doc.name, otp_code), update_modified=False
		)
		# Committed before the lock is let go, so the next request's count sees this row.
		frappe.db.commit()
		otp_guard.note_send(address, who)

	send_results = []
	send_error = None
	if send:
		try:
			if delivery_method in ["Email", "Both"] and email:
				email_result = send_otp(

					otp_code=otp_code,
					delivery_method="Email",
					email=email,
					phone=phone,
					otp_name=otp_doc.name,
				)
				if email_result:
					send_results.append(email_result)

			if delivery_method in ["SMS", "Both"] and phone:
				sms_result = send_otp(

					otp_code=otp_code, delivery_method="SMS", email=email, phone=phone, otp_name=otp_doc.name
				)
				if sms_result:
					send_results.append(sms_result)
		except Exception:
			frappe.log_error(
				message=f"OTP generated but failed to send: {frappe.get_traceback()}", title="OTP Generation"
			)
			# Real cause (SMTP error, gateway failure, etc.) is in Error Log above —
			# only a generic marker is returned, never raw exception text, since this
			# reaches the API response and ultimately the end customer.
			send_error = "delivery_failed"

		if not send_results:
			# Nobody received this code, so it must not stay live.
			frappe.db.set_value("OTP", otp_doc.name, "status", "Expired", update_modified=False)
			frappe.db.commit()

	return {
		"otp_code": otp_code,
		"name": otp_doc.name,
		"sent": len(send_results) > 0,
		"send_results": send_results,
		"send_error": send_error,
	}


def verify(otp_code, email=None, phone=None, purpose=None):
	# ── Sandbox short-circuit ────────────────────────────────────────────────
	# Use get_cached_doc so repeated verify() calls during a test run don't
	# incur extra DB round-trips for the settings read.
	settings = frappe.get_cached_doc("Ghost Settings")
	if _is_sandboxed(settings, email):
		sandbox_otp = getattr(settings, "sandbox_otp", None) or "000141"
		if otp_code == sandbox_otp:
			frappe.logger().debug("Ghost: sandbox short-circuit – OTP accepted")
			return {"valid": True, "sandbox": True}
		frappe.throw(_("Invalid OTP"))
	# ─────────────────────────────────────────────────────────────────────────

	if not email and not phone:
		frappe.throw(_("Invalid OTP"))
	if otp_guard.locked_for(email or phone):
		frappe.throw(_(TOO_MANY_FOR_ADDRESS))
	filters = {"status": "Valid", "purpose": purpose or "Login"}
	if email:
		filters["email"] = email
	else:
		filters["phone"] = phone
	name = frappe.db.get_value("OTP", filters, "name", order_by="creation desc")
	if not name:
		frappe.throw(_("Invalid OTP"))
	return check_code(name, otp_code)


def check_code(otp_name, otp_code):
	"""Check `otp_code` against one OTP row. A right code is used up; a wrong one is counted, and
	the fifth kills the row. Wrong guesses are also counted per address across all its codes: the
	tenth in 24 hours expires every live code for the address and locks it. The row is locked, so
	two requests cannot both use one code, and the counts are committed before the error is
	raised, or the failed request would roll them back."""
	row = frappe.db.get_value(
		"OTP",
		otp_name,
		["name", "status", "expiry", "code_hash", "otp_code", "wrong_guesses", "email", "phone"],
		as_dict=True,
		for_update=True,
	)
	if not row or row.status != "Valid":
		frappe.throw(_("Invalid OTP"))
	address = row.email or row.phone
	if otp_guard.locked_for(address):
		_expire_live_codes(row)
		frappe.db.commit()
		frappe.throw(_(TOO_MANY_FOR_ADDRESS))
	if get_datetime(row.expiry) < now_datetime():
		frappe.db.set_value("OTP", row.name, "status", "Expired", update_modified=False)
		frappe.db.commit()
		frappe.throw(_("OTP has expired"))
	stored = row.code_hash
	if not stored and row.otp_code:
		# Written in clear by the old code between migrate and restart: hash it now.
		stored = otp_guard.code_hash(row.name, row.otp_code)
		frappe.db.set_value("OTP", row.name, {"code_hash": stored, "otp_code": None}, update_modified=False)
	if otp_guard.code_matches(row.name, otp_code, stored):
		frappe.db.set_value("OTP", row.name, "status", "Used")
		return {"valid": True}

	guesses = cint(row.wrong_guesses) + 1
	dead = guesses >= otp_guard.MAX_WRONG_GUESSES
	values = {"wrong_guesses": guesses}
	if dead:
		values["status"] = "Expired"
	frappe.db.set_value("OTP", row.name, values, update_modified=False)
	locked = bool(address) and otp_guard.note_wrong_guess(address)
	if locked:
		_expire_live_codes(row)
	frappe.db.commit()
	if locked:
		frappe.throw(_(TOO_MANY_FOR_ADDRESS))
	if dead:
		frappe.throw(_("Too many wrong codes. Please request a new one."))
	frappe.throw(_("Invalid OTP"))


TOO_MANY_FOR_ADDRESS = "Too many wrong codes for this address. Please try again later."


def _expire_live_codes(row):
	"""Expire every live code for the row's address."""
	where = {"email": row.email} if row.email else {"phone": row.phone}
	frappe.db.set_value("OTP", {**where, "status": "Valid"}, "status", "Expired", update_modified=False)
