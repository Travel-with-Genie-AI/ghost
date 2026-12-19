"""Phone (WhatsApp) sign-in endpoints. The rules are in ghost/phone_login.py.

A refusal is HTTP 400, or 429 for a wait or a limit, with `message` (for the guest),
`error_code` and `retry_in`. Never 401 or 403: the website treats those as a broken session
and may drop the guest's session. Never 5xx: a proxy may replace the body.
"""

import frappe
import frappe.rate_limiter
from frappe import _

from ghost import phone_login
from ghost.phone_login import PhoneLoginError


@frappe.whitelist(allow_guest=True, methods=["GET"])
def options():
	"""What the sign-in sheet may offer. True only when phone sign-in is open to everyone."""
	return {"whatsapp": phone_login.mode() == phone_login.MODE_ON}


@frappe.whitelist(methods=["POST"])
@frappe.rate_limiter.rate_limit(limit=30, seconds=60 * 60)
def send_code(phone=None, turnstile_token=None):
	return _step(
		phone_login.send_code,
		phone,
		hide=(phone, turnstile_token),
		session_user=frappe.session.user,
		ip=_ip(),
		turnstile_token=turnstile_token,
	)


@frappe.whitelist(methods=["POST"])
@frappe.rate_limiter.rate_limit(limit=60, seconds=60 * 60)
def verify_code(phone=None, code=None, first_name=None, last_name=None):
	return _step(
		phone_login.verify_and_sign_in,
		phone,
		code,
		hide=(phone, code),
		session_user=frappe.session.user,
		first_name=first_name,
		last_name=last_name,
	)


def _step(fn, raw_phone, *args, hide=(), **kwargs):
	"""Run one step for this request. Frappe copies the request's form (the number, the code)
	into every Error Log written while it runs, so the form is put away until the step is done.
	Anything unexpected is rolled back and answered like a failed send, with the number and the
	code masked in the log."""
	saved = getattr(frappe.local, "form_dict", None)
	frappe.local.form_dict = frappe._dict()
	try:
		return fn(raw_phone, *args, **kwargs)
	except PhoneLoginError as exc:
		return _refuse(exc)
	except Exception:
		frappe.db.rollback()
		phone_login.log("Phone sign-in: unexpected error", _masked(frappe.get_traceback(), raw_phone, hide))
		return _refuse(PhoneLoginError("send_failed", 400, _(phone_login.UNAVAILABLE)))
	finally:
		frappe.local.form_dict = saved


def _masked(text, raw_phone, hide):
	try:
		text = phone_login.masked(text, phone_login.normalize(raw_phone))
	except PhoneLoginError:
		pass
	for value in hide:
		if value:
			text = text.replace(str(value), "<hidden>")
	return text


def _ip():
	return getattr(frappe.local, "request_ip", None) or "unknown"


def _refuse(exc):
	# frappe.throw on the way may have queued the same text as a pop-up message; the answer
	# already carries it.
	frappe.clear_messages()
	frappe.local.response["http_status_code"] = exc.http_status
	frappe.local.response["message"] = str(exc)
	frappe.local.response["error_code"] = exc.code
	if exc.retry_in:
		frappe.local.response["retry_in"] = int(exc.retry_in)
	return None
