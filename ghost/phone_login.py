"""Sign-in with a code sent to a phone number.

The code is an OTP row like an email code (hashed, five guesses, ten minutes), with two
differences: it belongs to the ghost session that asked for it, and the row holds a keyed hash
of the number, never the number. Which account a number opens is decided by User.verified_phone,
which only this module writes. mobile_no is never trusted: anyone can type a number into it.
"""

import hashlib
import hmac
import re
import secrets
import uuid

import frappe
import requests
from frappe import _
from frappe.utils import add_to_date, cint, get_datetime, now_datetime
from frappe.utils.password import get_encryption_key

from ghost import otp_guard
from ghost.api.ghost import is_ghost_user

PURPOSE = "Phone Login"
MODE_OFF, MODE_TEST, MODE_ON = "Off", "Test numbers", "On"
PHONE_ACCOUNT_DOMAIN = "mobile.login"

WINDOW_MINUTES = 15
SENDS_PER_PHONE_WINDOW = 4
SLOW_MODE_AFTER = 12  # sends to one number in 24 h with no sign-in
SLOW_SENDS_PER_WINDOW = 1
SENDS_PER_SESSION_HOUR = 5
PHONES_PER_SESSION_DAY = 3
SENDS_PER_IP_HOUR = 10
SENDS_PER_IP_DAY = 30

UNAVAILABLE = "WhatsApp sign-in isn't available right now. Use email instead."
TURNSTILE_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


class PhoneLoginError(frappe.ValidationError):
	"""Why a phone sign-in step was refused. The message is shown to the guest."""

	def __init__(self, code, http_status, message, retry_in=None):
		super().__init__(message)
		self.code = code
		self.http_status = http_status
		self.retry_in = retry_in


def normalize(raw):
	digits = re.sub(r"[\s\-().]", "", str(raw or ""))
	if digits.startswith("+91"):
		digits = digits[3:]
	elif digits.startswith("91") and len(digits) == 12:
		digits = digits[2:]
	elif digits.startswith("0") and len(digits) == 11:
		digits = digits[1:]
	if not re.fullmatch(r"[6-9]\d{9}", digits):
		raise PhoneLoginError(
			"country", 400, _("WhatsApp sign-in works with Indian numbers for now. Use email instead.")
		)
	return "+91" + digits


def hashed(kind, value):
	"""What an OTP row stores instead of a number or an IP address."""
	digest = hmac.new(get_encryption_key().encode(), f"ghost {kind} {value}".encode(), hashlib.sha256)
	return f"{kind}_{digest.hexdigest()[:32]}"


def mode():
	return frappe.db.get_single_value("Ghost Settings", "phone_login_mode") or MODE_OFF


def open_to(phone):
	current = mode()
	if current == MODE_ON:
		return True
	if current != MODE_TEST:
		return False
	listed = frappe.db.get_single_value("Ghost Settings", "phone_login_test_numbers") or ""
	return phone in _numbers(re.split(r"[\n,;]+", listed))


def _numbers(lines):
	"""The +91 numbers among `lines`, however each was typed. Lines that are not one are skipped."""
	numbers = set()
	for line in lines:
		try:
			numbers.add(normalize(line))
		except PhoneLoginError:
			pass
	return numbers


def send_code(raw_phone, *, session_user, ip, turnstile_token=None):
	if not is_ghost_user(session_user):
		raise PhoneLoginError("not_guest", 400, _("Sign-in must start from a guest session."))
	phone = normalize(raw_phone)
	if not open_to(phone):
		raise PhoneLoginError("off", 400, _(UNAVAILABLE))
	if not _passes_turnstile(turnstile_token, ip):
		raise PhoneLoginError("robot", 400, _("Please confirm you are not a robot and try again."))

	phone_key, ip_key = hashed("ph", phone), hashed("ip", ip or "unknown")
	_check_limits(phone_key, ip_key, session_user)

	settings = frappe.get_single("Ghost Settings")
	code = str(secrets.randbelow(10**6)).zfill(6)
	row = frappe.get_doc(
		{
			"doctype": "OTP",
			"purpose": PURPOSE,
			"phone": phone_key,
			"user": session_user,
			"ip_hash": ip_key,
			"delivery_method": "SMS",
			"status": "Valid",
		}
	).insert(ignore_permissions=True)
	frappe.db.set_value("OTP", row.name, "code_hash", otp_guard.code_hash(row.name, code), update_modified=False)
	frappe.db.commit()  # the row counts against the limits whatever happens to the send

	try:
		if not settings.sms_sender:
			raise RuntimeError("no sender")
		frappe.get_attr(settings.sms_sender)(otp_code=code, phone=phone, otp_name=row.name)
	except Exception as exc:
		frappe.db.set_value("OTP", row.name, "status", "Expired", update_modified=False)
		frappe.db.commit()
		# The exception may carry the request or the number; log its type only.
		log("Phone sign-in: code not sent", type(exc).__name__)
		raise PhoneLoginError("send_failed", 400, _(UNAVAILABLE)) from None
	return {
		"sent": True,
		"expires_in": cint(settings.expiry_time_minutes or 10) * 60,
		"resend_in": otp_guard.RESEND_COOLDOWN_SECONDS,
	}



def verify_and_sign_in(raw_phone, code, *, session_user, first_name=None, last_name=None):
	from ghost.ghost.doctype.otp.otp import check_code

	if not is_ghost_user(session_user):
		return _signed_in_already(raw_phone, session_user)
	phone = normalize(raw_phone)
	if not open_to(phone):
		raise PhoneLoginError("off", 400, _(UNAVAILABLE))
	name = frappe.db.get_value(
		"OTP",
		{"purpose": PURPOSE, "phone": hashed("ph", phone), "user": session_user, "status": "Valid"},
		"name",
		order_by="creation desc",
	)
	if not name:
		raise PhoneLoginError("invalid", 400, _("That code isn't right or has expired. Request a new one."))
	try:
		check_code(name, str(code or "").strip())
	except frappe.ValidationError as exc:
		raise PhoneLoginError("invalid", 400, str(exc)) from None
	return _sign_in(session_user, phone, first_name, last_name)


def _signed_in_already(raw_phone, session_user):
	"""A retry of a sign-in whose answer never reached the browser. The browser still holds the
	ghost's token, which now belongs to the account, so the retry arrives as that account. It
	gets fresh tokens, with no code checked or used, only when the account holds this number
	as proven. Any other caller that is not a ghost is refused."""
	from ghost.api.ghost import _already_converted

	not_guest = PhoneLoginError("not_guest", 400, _("Sign-in must start from a guest session."))
	try:
		phone = normalize(raw_phone)
	except PhoneLoginError:
		raise not_guest from None
	account = frappe.db.get_value("User", {"name": session_user, "verified_phone": phone, "enabled": 1}, "name")
	if not account or "System Manager" in frappe.get_roles(account):
		raise not_guest
	if not open_to(phone):
		raise PhoneLoginError("off", 400, _(UNAVAILABLE))
	result = _already_converted(account)
	frappe.db.commit()
	result["phone"] = phone
	return result


def _sign_in(ghost_email, phone, first_name, last_name):
	from ghost.api.ghost import complete_conversion

	lock = "ghost_phone_" + hashed("ph", phone)
	# Two devices, one number, the same second: one at a time.
	if not frappe.db.sql("select get_lock(%s, 10)", lock)[0][0]:
		raise PhoneLoginError("wait", 429, _("Please try again in a few seconds."), 5)
	try:
		target = frappe.db.get_value("User", {"verified_phone": phone}, ["name", "enabled"], as_dict=True)
		if target and not target.enabled:
			raise PhoneLoginError("disabled", 400, _("This account is disabled. Please contact support."))
		if target and "System Manager" in frappe.get_roles(target.name):
			raise PhoneLoginError("staff", 400, _("Please sign in with email."))
		real = target.name if target else f"phone_{uuid.uuid4().hex[:12]}@{PHONE_ACCOUNT_DOMAIN}"
		result = complete_conversion(ghost_email, real, first_name=first_name, last_name=last_name)
		_claim_number(real, phone)
		frappe.db.commit()
	finally:
		frappe.db.sql("select release_lock(%s)", lock)
	for path in frappe.get_hooks("ghost_phone_verified") or []:
		try:
			frappe.get_attr(path)(real, phone)
		except Exception:
			log("Phone sign-in: hook failed", f"{path}\n{masked(frappe.get_traceback(), phone)}")
	frappe.db.commit()
	result["phone"] = phone
	return result


def _claim_number(user, phone):
	"""Mark `user` as the proven holder of `phone`. mobile_no is unique in the database, so any
	other account that merely typed this number gives it up first."""
	digits = phone.lstrip("+")
	holders = frappe.db.sql(
		"""select name from `tabUser` where name != %s
		and regexp_replace(ifnull(mobile_no, ''), '[^0-9]', '') in (%s, %s, %s)""",
		(user, digits, digits[2:], "0" + digits[2:]),
	)
	for (name,) in holders:
		frappe.db.set_value("User", name, "mobile_no", None, update_modified=False)
	frappe.db.set_value(
		"User", user, {"verified_phone": phone, "phone_verified_at": now_datetime(), "mobile_no": phone}
	)


def masked(text, phone):
	"""`text` without the number, in any of the shapes it is written in (+91…, 91…, the 10 digits)."""
	return str(text or "").replace(phone[3:], "<phone>")

def _count(since, **filters):
	return frappe.db.count("OTP", {"purpose": PURPOSE, "creation": [">=", since], **filters})


def _check_limits(phone_key, ip_key, session_user):
	now = now_datetime()
	hour_ago, day_ago = add_to_date(now, hours=-1), add_to_date(now, hours=-24)
	window_start = add_to_date(now, minutes=-WINDOW_MINUTES)
	too_many = _("Too many codes. Try again later, or use email.")

	for filters in ({"phone": phone_key}, {"user": session_user}):
		last = frappe.db.get_value("OTP", {"purpose": PURPOSE, **filters}, "creation", order_by="creation desc")
		if last:
			since = (now - get_datetime(last)).total_seconds()
			if since < otp_guard.RESEND_COOLDOWN_SECONDS:
				wait = int(otp_guard.RESEND_COOLDOWN_SECONDS - since) + 1
				raise PhoneLoginError(
					"wait", 429, _("Please wait {0} seconds before asking for another code.").format(wait), wait
				)

	if _count(hour_ago, user=session_user) >= SENDS_PER_SESSION_HOUR:
		raise PhoneLoginError("limit", 429, too_many, 3600)
	asked = set(
		frappe.get_all(
			"OTP", filters={"purpose": PURPOSE, "user": session_user, "creation": [">=", day_ago]}, pluck="phone"
		)
	)
	if phone_key not in asked and len(asked) >= PHONES_PER_SESSION_DAY:
		raise PhoneLoginError("limit", 429, too_many, 3600)
	if _count(hour_ago, ip_hash=ip_key) >= SENDS_PER_IP_HOUR or _count(day_ago, ip_hash=ip_key) >= SENDS_PER_IP_DAY:
		raise PhoneLoginError("limit", 429, too_many, 3600)

	# Per number: a short window, so someone asking for codes to another person's number can
	# keep them out for 15 minutes at most. A number that got many codes and never signed in
	# is slowed to one code per window, and the team is told.
	last_sign_in = frappe.db.get_value(
		"OTP", {"purpose": PURPOSE, "phone": phone_key, "status": "Used"}, "creation", order_by="creation desc"
	)
	unanswered_since = max(day_ago, get_datetime(last_sign_in)) if last_sign_in else day_ago
	unanswered = frappe.db.count(
		"OTP", {"purpose": PURPOSE, "phone": phone_key, "creation": [">", unanswered_since], "status": ["!=", "Used"]}
	)
	allowed = SENDS_PER_PHONE_WINDOW
	if unanswered >= SLOW_MODE_AFTER:
		allowed = SLOW_SENDS_PER_WINDOW
		_alert("number in slow mode", f"{phone_key[:11]}: {unanswered} codes in 24 hours and no sign-in")
	in_window = frappe.get_all(
		"OTP",
		filters={"purpose": PURPOSE, "phone": phone_key, "creation": [">=", window_start]},
		pluck="creation",
		order_by="creation desc",
	)
	if len(in_window) >= allowed:
		wait = max(1, int((get_datetime(in_window[allowed - 1]) - window_start).total_seconds()) + 1)
		raise PhoneLoginError(
			"limit",
			429,
			_("Too many codes for this number. Try again in {0} minutes, or use email.").format((wait + 59) // 60),
			wait,
		)


def _passes_turnstile(token, ip):
	"""Cloudflare Turnstile, only when the site has a secret for it. Fails closed: email is
	always there as the other way in."""
	secret = frappe.conf.get("turnstile_secret_key")
	if not secret:
		return True
	if not token:
		return False
	try:
		answer = requests.post(TURNSTILE_URL, data={"secret": secret, "response": token, "remoteip": ip}, timeout=5)
		return bool(answer.json().get("success"))
	except Exception:
		return False


def log(title, message):
	"""Write an Error Log entry without the request. Frappe stores the request's form (here the
	number, the code, the Turnstile token) with every entry; and an empty message makes it
	store a traceback with local variables instead. Neither may reach the log."""
	saved = getattr(frappe.local, "form_dict", None)
	frappe.local.form_dict = frappe._dict()
	try:
		frappe.log_error(title=title, message=str(message or "-"))
	except Exception:
		pass
	finally:
		frappe.local.form_dict = saved


def _alert(kind, detail=""):
	"""Error Log here; other apps (Slack) through the ghost_phone_alert hook. At most once an
	hour per kind."""
	try:
		key = f"ghost:phone_alert:{kind}"
		if frappe.cache.get_value(key):
			return
		frappe.cache.set_value(key, 1, expires_in_sec=3600)
		log(f"Phone sign-in: {kind}", detail)
		for path in frappe.get_hooks("ghost_phone_alert") or []:
			try:
				frappe.get_attr(path)(kind, detail)
			except Exception:
				pass
	except Exception:
		pass
