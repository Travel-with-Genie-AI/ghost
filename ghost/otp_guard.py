"""Rules every one-time code obeys: how it is stored, how often one may be sent, when the
sandbox code counts. No endpoints here."""

import hashlib
import hmac
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, get_datetime, now_datetime
from frappe.utils.password import get_encryption_key

MAX_WRONG_GUESSES = 5
RESEND_COOLDOWN_SECONDS = 30
SEND_WINDOW_MINUTES = 15
DEFAULT_SENDS_PER_WINDOW = 5
SENDS_PER_ADDRESS_WINDOW = 12
WRONG_GUESSES_PER_ADDRESS = 10
WRONG_GUESS_WINDOW_SECONDS = 24 * 60 * 60
SEND_LOCK_WAIT_SECONDS = 5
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


def _key(kind, *parts):
	"""A Redis key for one address (and asker). Hashed, so Redis holds no addresses."""
	digest = hashlib.sha256("|".join(str(p or "").strip().lower() for p in parts).encode()).hexdigest()
	return frappe.cache.make_key(f"ghost_otp:{kind}:{digest}")


def asker():
	"""Who is asking for a code: the guest session if there is one, else the caller's IP. The
	website asks without a guest session, so for it this is the IP."""
	from ghost.api.ghost import is_ghost_user

	user = frappe.session.user
	if is_ghost_user(user):
		return "user:" + user
	ip = getattr(frappe.local, "request_ip", None)
	if ip:
		return "ip:" + ip
	return "user:" + str(user)


def _stored_int(key):
	return int(frappe.cache.get(key) or 0)


def _seconds_left(key, default):
	ttl = frappe.cache.ttl(key)
	return ttl if ttl and ttl > 0 else default


@contextmanager
def send_lock(address):
	"""One send at a time per address, so parallel requests cannot all pass the count before any
	of them has saved its row. The holder commits its row before letting go."""
	lock = frappe.cache.lock(
		_key("send_lock", address), timeout=30, blocking_timeout=SEND_LOCK_WAIT_SECONDS
	)
	if not lock.acquire():
		raise TooSoon(_("Please wait a moment and try again."), 5)
	try:
		yield
	finally:
		try:
			lock.release()
		except Exception:
			pass  # it expired on its own


def check_send_allowed(*, email=None, phone=None, max_sends=None, who=None):
	"""Refuse a send that comes too soon or too often. Call inside `send_lock(address)`.

	- 30 seconds between two codes, and `max_sends` (5) in 15 minutes, per address and asker.
	- At most 12 codes to one address in 15 minutes, whoever asks. Counted from the OTP table,
	  so clearing the cache does not reset it.
	- None while the address is locked for wrong guesses.

	Counting per asker means a stranger asking for codes to someone's address uses up their own
	allowance, not that person's.
	"""
	if not email and not phone:
		frappe.throw(_("Email or phone is required"))
	address = email or phone
	who = who or asker()

	locked = locked_for(address)
	if locked:
		minutes = (locked + 59) // 60
		raise TooSoon(_("Too many wrong codes for this address. Try again in {0} minutes.").format(minutes), locked)

	if RESEND_COOLDOWN_SECONDS > 0:
		wait = _seconds_left(_key("gap", address, who), 0)
		if wait:
			raise TooSoon(_("Please wait {0} seconds before asking for another code.").format(wait), wait)

	limit = cint(max_sends) or DEFAULT_SENDS_PER_WINDOW
	sends = _key("sends", address, who)
	if _stored_int(sends) >= limit:
		wait = _seconds_left(sends, SEND_WINDOW_MINUTES * 60)
		raise TooSoon(_("Too many codes for this address. Try again in {0} minutes.").format((wait + 59) // 60), wait)

	cap = max(SENDS_PER_ADDRESS_WINDOW, limit)
	now = now_datetime()
	window_start = add_to_date(now, minutes=-SEND_WINDOW_MINUTES)
	where = {"email": email} if email else {"phone": phone}
	sent = frappe.get_all(
		"OTP", filters={**where, "creation": [">=", window_start]}, pluck="creation", order_by="creation desc"
	)
	if len(sent) >= cap:
		oldest = get_datetime(sent[cap - 1])
		wait = max(1, int((oldest - window_start).total_seconds()) + 1)
		raise TooSoon(_("Too many codes for this address. Try again in {0} minutes.").format((wait + 59) // 60), wait)


def note_send(address, who=None):
	"""Count a code that was saved for `address`."""
	who = who or asker()
	if RESEND_COOLDOWN_SECONDS > 0:
		frappe.cache.set(_key("gap", address, who), 1, ex=RESEND_COOLDOWN_SECONDS)
	_count(_key("sends", address, who), SEND_WINDOW_MINUTES * 60)


def _count(key, window_seconds):
	count = frappe.cache.incr(key)
	if count == 1 or frappe.cache.ttl(key) < 0:
		frappe.cache.expire(key, window_seconds)
	return count


def locked_for(address):
	"""Seconds left while `address` is locked for wrong guesses, else 0."""
	key = _key("wrong", address)
	if _stored_int(key) >= WRONG_GUESSES_PER_ADDRESS:
		return _seconds_left(key, WRONG_GUESS_WINDOW_SECONDS)
	return 0


def note_wrong_guess(address):
	"""Count a wrong guess against `address`, across all its codes. True once it is locked."""
	return _count(_key("wrong", address), WRONG_GUESS_WINDOW_SECONDS) >= WRONG_GUESSES_PER_ADDRESS


def sandbox_allowed():
	"""The fixed sandbox code is honoured only on a site whose config says so. A tick in Ghost
	Settings alone must never open every account on a live site."""
	return bool(frappe.conf.get("ghost_otp_sandbox"))
