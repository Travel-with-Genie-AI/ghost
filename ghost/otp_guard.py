"""Rules every one-time code obeys: how it is stored, how often one may be sent, when the
sandbox code counts. No endpoints here."""

import hashlib
import hmac

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, get_datetime, now_datetime
from frappe.utils.password import get_encryption_key

MAX_WRONG_GUESSES = 5
RESEND_COOLDOWN_SECONDS = 30
SEND_WINDOW_MINUTES = 15
DEFAULT_SENDS_PER_WINDOW = 5
KEEP_DAYS = 7


def code_hash(otp_name, code):
	"""What is stored instead of the code. Keyed with the site's encryption key, so the table
	alone (a leak, an over-wide permission) does not give the codes away."""
	message = f"ghost otp {otp_name}:{code}".encode()
	return hmac.new(get_encryption_key().encode(), message, hashlib.sha256).hexdigest()


def code_matches(otp_name, code, stored):
	if not stored or not code:
		return False
	return hmac.compare_digest(code_hash(otp_name, str(code)), str(stored))


class TooSoon(frappe.ValidationError):
	"""A code was asked for too often. `retry_in` is how many seconds to wait."""

	def __init__(self, message, retry_in):
		super().__init__(message)
		self.retry_in = int(retry_in)


def check_send_allowed(*, email=None, phone=None, max_sends=None):
	"""Refuse a send that comes too soon or too often for this address.

	Counted on the address alone: the old count also took a `user` from the request, and changing
	it started the count again. The window is 15 minutes, not an hour, so someone asking for codes
	to another person's address cannot keep that person out for long.
	"""
	if not email and not phone:
		frappe.throw(_("Email or phone is required"))
	address = {"email": email} if email else {"phone": phone}
	now = now_datetime()
	window_start = add_to_date(now, minutes=-SEND_WINDOW_MINUTES)
	sent = frappe.get_all(
		"OTP", filters={**address, "creation": [">=", window_start]}, pluck="creation", order_by="creation desc"
	)
	if sent:
		since_last = (now - get_datetime(sent[0])).total_seconds()
		if since_last < RESEND_COOLDOWN_SECONDS:
			wait = int(RESEND_COOLDOWN_SECONDS - since_last) + 1
			raise TooSoon(_("Please wait {0} seconds before asking for another code.").format(wait), wait)
	limit = cint(max_sends) or DEFAULT_SENDS_PER_WINDOW
	if len(sent) >= limit:
		oldest = get_datetime(sent[limit - 1])
		wait = max(1, int((oldest - window_start).total_seconds()) + 1)
		minutes = (wait + 59) // 60
		raise TooSoon(_("Too many codes for this address. Try again in {0} minutes.").format(minutes), wait)


def sandbox_allowed():
	"""The fixed sandbox code is honoured only on a site whose config says so. A tick in Ghost
	Settings alone must never open every account on a live site."""
	return bool(frappe.conf.get("ghost_otp_sandbox"))
