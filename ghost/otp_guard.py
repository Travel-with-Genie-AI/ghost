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
