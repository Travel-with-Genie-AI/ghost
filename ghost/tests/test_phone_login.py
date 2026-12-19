import unittest
from unittest import mock

import frappe

from ghost import otp_guard, phone_login
from ghost.api.ghost import create_ghost_session
from ghost.phone_login import PhoneLoginError

SENT = []
PHONE = "+919800000001"


def fake_sender(otp_code, phone, otp_name=None, **kwargs):
	"""Stands in for the WhatsApp sender. Ghost Settings.sms_sender points here in tests."""
	SENT.append({"code": otp_code, "phone": phone, "otp": otp_name})
	return {"send_id": "TEST"}


def failing_sender(otp_code, phone, otp_name=None, **kwargs):
	raise RuntimeError("not sent")


def age_rows(minutes, **filters):
	where = " and ".join(f"`{k}` = %s" for k in filters)
	frappe.db.sql(
		f"update `tabOTP` set creation = creation - interval {int(minutes)} minute where purpose = 'Phone Login' and {where}",
		tuple(filters.values()),
	)


class FakeRequest:
	"""Enough of a request for Frappe to copy its form into an Error Log, as it does live."""

	method = "POST"
	path = "/api/method/ghost.api.phone.send_code"
	referrer = None


class AsIfInARequest:
	"""Frappe stores the request's form (the number, the code) with every Error Log written
	during a request. Tests have no request, so these put one in place."""

	def __init__(self, **form):
		self.form = form

	def __enter__(self):
		self.saved = (getattr(frappe.local, "request", None), getattr(frappe.local, "form_dict", None))
		frappe.local.request = FakeRequest()
		frappe.local.form_dict = frappe._dict(self.form)
		self.since = frappe.utils.now_datetime()
		return self

	def __exit__(self, *exc):
		frappe.local.request, frappe.local.form_dict = self.saved
		return False

	def error_logs(self):
		return frappe.as_json(
			frappe.get_all(
				"Error Log",
				filters={"creation": [">=", self.since]},
				fields=["method", "error", "metadata"],
			)
		)


class PhoneCase(unittest.TestCase):
	MODE = "On"

	def setUp(self):
		frappe.set_user("Administrator")
		from ghost.setup import ensure_user_fields

		ensure_user_fields()
		s = frappe.get_single("Ghost Settings")
		s.enable_ghost_feature = 1
		s.ghost_role = "Ghost"
		s.sandbox_mode = 0
		s.phone_login_mode = self.MODE
		s.phone_login_test_numbers = "+919800000099"
		s.sms_sender = "ghost.tests.test_phone_login.fake_sender"
		s.save()
		frappe.db.delete("OTP", {"purpose": "Phone Login"})
		frappe.db.sql("delete from `tabUser` where name like 'phone\\_%%@mobile.login'")
		frappe.db.commit()
		SENT.clear()
		# Frappe refuses new users after 60 in an hour; these tests make more ghosts than that.
		self._throttle = frappe.conf.get("throttle_user_limit")
		frappe.conf["throttle_user_limit"] = 100000
		self._cooldown = otp_guard.RESEND_COOLDOWN_SECONDS
		otp_guard.RESEND_COOLDOWN_SECONDS = 0

	def tearDown(self):
		otp_guard.RESEND_COOLDOWN_SECONDS = self._cooldown
		frappe.conf.pop("turnstile_secret_key", None)
		if self._throttle is None:
			frappe.conf.pop("throttle_user_limit", None)
		else:
			frappe.conf["throttle_user_limit"] = self._throttle
		frappe.set_user("Administrator")

	def ghost(self):
		frappe.set_user("Administrator")
		return create_ghost_session()["user"]


class TestSetup(PhoneCase):
	def test_the_user_fields_exist_and_the_phone_is_unique(self):
		meta = frappe.get_meta("User")
		self.assertEqual(meta.get_field("verified_phone").unique, 1)
		self.assertEqual(meta.get_field("verified_phone").read_only, 1)
		self.assertEqual(meta.get_field("phone_verified_at").fieldtype, "Datetime")

	def test_setup_runs_on_install_and_migrate(self):
		from ghost import hooks

		self.assertIn("ghost.setup.ensure_user_fields", hooks.after_migrate)

	def test_the_mode_ships_off(self):
		field = frappe.get_meta("Ghost Settings").get_field("phone_login_mode")
		self.assertEqual(field.options.split("\n"), ["Off", "Test numbers", "On"])
		self.assertEqual(field.default, "Off")

	def test_otp_rows_can_be_phone_login_rows(self):
		meta = frappe.get_meta("OTP")
		self.assertIn("Phone Login", meta.get_field("purpose").options.split("\n"))
		self.assertTrue(meta.get_field("ip_hash"))


class TestNumbers(PhoneCase):
	def test_indian_mobiles_in_any_common_shape_become_e164(self):
		for raw in ("+919800000001", "+91 98000 00001", "919800000001", "09800000001", "9800000001", "+91-98000-00001"):
			self.assertEqual(phone_login.normalize(raw), PHONE, raw)

	def test_anything_else_is_refused(self):
		for raw in ("+14155550100", "+915800000001", "98000", "", None, "+91980000000199", "abc"):
			with self.assertRaises(PhoneLoginError) as ctx:
				phone_login.normalize(raw)
			self.assertEqual(ctx.exception.code, "country")


class TestMode(PhoneCase):
	MODE = "Test numbers"

	def test_only_listed_numbers_get_a_code_in_test_mode(self):
		with self.assertRaises(PhoneLoginError) as ctx:
			phone_login.send_code(PHONE, session_user=self.ghost(), ip="10.0.0.1")
		self.assertEqual(ctx.exception.code, "off")
		phone_login.send_code("+919800000099", session_user=self.ghost(), ip="10.0.0.1")
		self.assertEqual([s["phone"] for s in SENT], ["+919800000099"])

	def test_a_test_number_may_be_listed_in_any_common_shape(self):
		frappe.db.set_single_value("Ghost Settings", "phone_login_test_numbers", "98000 00099\n+91 98000-00098\nnot a number")
		self.assertTrue(phone_login.open_to("+919800000099"))
		self.assertTrue(phone_login.open_to("+919800000098"))
		self.assertFalse(phone_login.open_to(PHONE))

	def test_off_means_nobody(self):
		frappe.db.set_single_value("Ghost Settings", "phone_login_mode", "Off")
		with self.assertRaises(PhoneLoginError):
			phone_login.send_code("+919800000099", session_user=self.ghost(), ip="10.0.0.1")
		self.assertEqual(SENT, [])


class TestSend(PhoneCase):
	def test_a_code_goes_to_the_sender_and_the_row_holds_only_hashes(self):
		ghost = self.ghost()
		out = phone_login.send_code("98000 00001", session_user=ghost, ip="10.0.0.1")
		self.assertEqual(out, {"sent": True, "expires_in": 600, "resend_in": 0})
		self.assertEqual(len(SENT), 1)
		self.assertEqual(SENT[0]["phone"], PHONE)
		self.assertRegex(SENT[0]["code"], r"^\d{6}$")
		row = frappe.get_doc("OTP", SENT[0]["otp"])
		self.assertEqual((row.purpose, row.user, row.status), ("Phone Login", ghost, "Valid"))
		self.assertEqual(row.phone, phone_login.hashed("ph", PHONE))
		self.assertEqual(row.ip_hash, phone_login.hashed("ip", "10.0.0.1"))
		stored = frappe.as_json(row.as_dict())
		self.assertNotIn("9800000001", stored)
		self.assertNotIn(SENT[0]["code"], stored)
		self.assertNotIn("10.0.0.1", stored)

	def test_only_a_ghost_session_may_ask(self):
		for user in ("Guest", "Administrator"):
			with self.assertRaises(PhoneLoginError) as ctx:
				phone_login.send_code(PHONE, session_user=user, ip="10.0.0.1")
			self.assertEqual((ctx.exception.code, ctx.exception.http_status), ("not_guest", 400))

	def test_a_sender_that_fails_gives_one_plain_error_and_kills_the_row(self):
		frappe.db.set_single_value("Ghost Settings", "sms_sender", "ghost.tests.test_phone_login.failing_sender")
		with self.assertRaises(PhoneLoginError) as ctx:
			phone_login.send_code(PHONE, session_user=self.ghost(), ip="10.0.0.1")
		self.assertEqual((ctx.exception.code, ctx.exception.http_status), ("send_failed", 400))
		self.assertEqual(frappe.db.count("OTP", {"purpose": "Phone Login", "status": "Valid"}), 0)

	def test_the_error_log_never_holds_the_number_or_the_code(self):
		frappe.db.set_single_value("Ghost Settings", "sms_sender", "ghost.tests.test_phone_login.failing_sender")
		ghost = self.ghost()
		with AsIfInARequest(phone="98000 00001", code="246813", turnstile_token="tok") as request:
			with self.assertRaises(PhoneLoginError):
				phone_login.send_code("98000 00001", session_user=ghost, ip="10.0.0.1")
		logged = request.error_logs()
		self.assertIn("Phone sign-in: code not sent", logged)
		for secret in ("9800000001", "98000 00001", "246813"):
			self.assertNotIn(secret, logged)

	def test_no_sender_configured_is_the_same_error(self):
		frappe.db.set_single_value("Ghost Settings", "sms_sender", "")
		with self.assertRaises(PhoneLoginError) as ctx:
			phone_login.send_code(PHONE, session_user=self.ghost(), ip="10.0.0.1")
		self.assertEqual(ctx.exception.code, "send_failed")

	def test_turnstile_is_checked_only_when_a_secret_is_configured(self):
		phone_login.send_code(PHONE, session_user=self.ghost(), ip="10.0.0.1")  # no secret: no check
		frappe.conf["turnstile_secret_key"] = "test-secret"
		with self.assertRaises(PhoneLoginError) as ctx:
			phone_login.send_code(PHONE, session_user=self.ghost(), ip="10.0.0.2")
		self.assertEqual(ctx.exception.code, "robot")
		answer = mock.Mock()
		answer.json.return_value = {"success": True}
		with mock.patch.object(phone_login.requests, "post", return_value=answer) as post:
			phone_login.send_code(PHONE, session_user=self.ghost(), ip="10.0.0.3", turnstile_token="tok")
		self.assertEqual(post.call_args.kwargs["data"]["response"], "tok")
		with mock.patch.object(phone_login.requests, "post", side_effect=RuntimeError("down")):
			with self.assertRaises(PhoneLoginError):
				phone_login.send_code(PHONE, session_user=self.ghost(), ip="10.0.0.4", turnstile_token="tok")


class TestLimits(PhoneCase):
	def send(self, phone=PHONE, ghost=None, ip=None):
		self.n = getattr(self, "n", 0) + 1
		return phone_login.send_code(
			phone, session_user=ghost or self.ghost(), ip=ip or f"10.1.{self.n // 200}.{self.n % 200}"
		)

	def test_thirty_seconds_between_sends_to_one_number(self):
		otp_guard.RESEND_COOLDOWN_SECONDS = 30
		self.send()
		with self.assertRaises(PhoneLoginError) as ctx:
			self.send()
		self.assertEqual(ctx.exception.code, "wait")
		self.assertTrue(0 < ctx.exception.retry_in <= 30)

	def test_four_codes_to_one_number_in_fifteen_minutes(self):
		for _ in range(4):
			self.send()
		with self.assertRaises(PhoneLoginError) as ctx:
			self.send()
		self.assertEqual((ctx.exception.code, ctx.exception.http_status), ("limit", 429))
		self.assertTrue(0 < ctx.exception.retry_in <= 15 * 60)
		age_rows(16, phone=phone_login.hashed("ph", PHONE))
		self.send()

	def test_slow_mode_after_twelve_unanswered_codes_in_a_day(self):
		alerts = []
		with mock.patch.object(phone_login, "_alert", side_effect=lambda kind, detail="": alerts.append(kind)):
			for _ in range(12):
				self.send()
				age_rows(16, phone=phone_login.hashed("ph", PHONE))
			self.send()  # the one slow-mode send this window allows
			with self.assertRaises(PhoneLoginError):
				self.send()
		self.assertIn("number in slow mode", alerts)

	def test_a_successful_sign_in_ends_slow_mode(self):
		for _ in range(12):
			self.send()
			age_rows(16, phone=phone_login.hashed("ph", PHONE))
		last = frappe.get_all("OTP", filters={"purpose": "Phone Login"}, order_by="creation desc", limit=1)[0].name
		frappe.db.set_value("OTP", last, "status", "Used")
		for _ in range(4):
			self.send()

	def test_five_sends_an_hour_and_three_numbers_a_day_per_session(self):
		ghost = self.ghost()
		for i in range(3):
			self.send(phone=f"+9198000001{i:02d}", ghost=ghost)
		with self.assertRaises(PhoneLoginError) as ctx:
			self.send(phone="+919800000199", ghost=ghost)
		self.assertEqual(ctx.exception.code, "limit")
		self.send(phone="+919800000100", ghost=ghost)
		self.send(phone="+919800000101", ghost=ghost)
		with self.assertRaises(PhoneLoginError):
			self.send(phone="+919800000102", ghost=ghost)  # the sixth send this hour

	def test_ten_sends_an_hour_per_ip(self):
		for i in range(10):
			self.send(phone=f"+9198000002{i:02d}", ip="10.9.9.9")
		with self.assertRaises(PhoneLoginError) as ctx:
			self.send(phone="+919800000299", ip="10.9.9.9")
		self.assertEqual(ctx.exception.code, "limit")
		self.send(phone="+919800000299", ip="10.9.9.10")

	def test_another_sessions_code_for_the_same_number_stays_alive(self):
		mine, theirs = self.ghost(), self.ghost()
		self.send(ghost=mine)
		self.send(ghost=theirs)
		rows = frappe.get_all("OTP", filters={"purpose": "Phone Login", "status": "Valid"}, pluck="user")
		self.assertEqual(sorted(rows), sorted([mine, theirs]))


HOOKED = []


def record_verified(user, phone):
	HOOKED.append((user, phone))


def leaky_hook(user, phone):
	raise RuntimeError(f"no WhatsApp contact for {phone}")


def hooks_with(name, paths):
	"""frappe.get_hooks, except that `name` lists `paths`."""
	real = frappe.get_hooks

	def get_hooks(hook=None, *args, **kwargs):
		if hook == name:
			return list(paths)
		return real(hook, *args, **kwargs)

	return mock.patch.object(frappe, "get_hooks", side_effect=get_hooks)


class SignInCase(PhoneCase):
	def setUp(self):
		super().setUp()
		HOOKED.clear()
		for name in frappe.get_all("User", filters={"verified_phone": ["like", "+9198000000%"]}, pluck="name"):
			frappe.delete_doc("User", name, force=True)
		frappe.db.sql("update `tabUser` set mobile_no = NULL where mobile_no like '%%9800000001'")

	def ask(self, ghost, phone=PHONE):
		frappe.set_user(ghost)
		phone_login.send_code(phone, session_user=ghost, ip="10.0.0.1")
		return SENT[-1]["code"]

	def sign_in(self, phone=PHONE):
		ghost = self.ghost()
		code = self.ask(ghost, phone)
		out = phone_login.verify_and_sign_in(phone, code, session_user=ghost)
		frappe.set_user("Administrator")
		return ghost, out


class TestSignIn(SignInCase):
	def test_a_new_number_gets_a_new_account_that_holds_it_as_proven(self):
		ghost, out = self.sign_in()
		self.assertRegex(out["user"], r"^phone_[0-9a-f]{12}@mobile\.login$")
		self.assertEqual(out["phone"], PHONE)
		self.assertTrue(out["access_token"] and out["refresh_token"])
		user = frappe.get_doc("User", out["user"])
		self.assertEqual((user.verified_phone, user.mobile_no, user.enabled), (PHONE, PHONE, 1))
		self.assertTrue(user.phone_verified_at)
		self.assertFalse(frappe.db.exists("User", ghost), "the ghost became the account")
		self.assertNotIn("9800000001", out["user"])

	def test_the_same_number_lands_in_the_same_account_next_time(self):
		_, first = self.sign_in()
		ghost, second = self.sign_in()
		self.assertEqual(second["user"], first["user"])
		self.assertFalse(frappe.db.get_value("User", ghost, "enabled"), "the ghost is retired, not left usable")

	def test_a_typed_number_opens_nothing_and_is_taken_away(self):
		if frappe.db.exists("User", "typed_number@example.com"):
			frappe.delete_doc("User", "typed_number@example.com", force=True)
		typed = (
			frappe.get_doc(
				{
					"doctype": "User",
					"email": "typed_number@example.com",
					"first_name": "T",
					"send_welcome_email": 0,
					"mobile_no": "+91 98000 00001",
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		_, out = self.sign_in()
		self.assertNotEqual(out["user"], typed)
		self.assertFalse(frappe.db.get_value("User", typed, "mobile_no"))
		self.assertEqual(frappe.db.get_value("User", out["user"], "mobile_no"), PHONE)
		frappe.delete_doc("User", typed, force=True)

	def test_only_the_session_that_asked_can_use_the_code(self):
		mine, theirs = self.ghost(), self.ghost()
		code = self.ask(mine)
		with self.assertRaises(PhoneLoginError) as ctx:
			phone_login.verify_and_sign_in(PHONE, code, session_user=theirs)
		self.assertEqual(ctx.exception.code, "invalid")
		phone_login.verify_and_sign_in(PHONE, code, session_user=mine)

	def test_five_wrong_codes_kill_it(self):
		ghost = self.ghost()
		code = self.ask(ghost)
		wrong = "000000" if code != "000000" else "111111"
		for _ in range(5):
			with self.assertRaises(PhoneLoginError):
				phone_login.verify_and_sign_in(PHONE, wrong, session_user=ghost)
		with self.assertRaises(PhoneLoginError):
			phone_login.verify_and_sign_in(PHONE, code, session_user=ghost)

	def test_switching_off_stops_a_code_already_sent(self):
		ghost = self.ghost()
		code = self.ask(ghost)
		frappe.db.set_single_value("Ghost Settings", "phone_login_mode", "Off")
		with self.assertRaises(PhoneLoginError) as ctx:
			phone_login.verify_and_sign_in(PHONE, code, session_user=ghost)
		self.assertEqual(ctx.exception.code, "off")

	def test_a_disabled_account_and_a_system_manager_are_never_opened(self):
		_, out = self.sign_in()
		frappe.db.set_value("User", out["user"], "enabled", 0)
		ghost = self.ghost()
		code = self.ask(ghost)
		with self.assertRaises(PhoneLoginError) as ctx:
			phone_login.verify_and_sign_in(PHONE, code, session_user=ghost)
		self.assertEqual(ctx.exception.code, "disabled")

		frappe.set_user("Administrator")
		frappe.db.set_value("User", out["user"], "enabled", 1)
		frappe.get_doc("User", out["user"]).add_roles("System Manager")
		ghost = self.ghost()
		frappe.db.sql("update `tabOTP` set creation = creation - interval 20 minute where purpose = 'Phone Login'")
		code = self.ask(ghost)
		with self.assertRaises(PhoneLoginError) as ctx:
			phone_login.verify_and_sign_in(PHONE, code, session_user=ghost)
		self.assertEqual(ctx.exception.code, "staff")

	def test_other_apps_hear_about_it_and_a_failing_hook_does_not_block(self):
		with hooks_with(
			"ghost_phone_verified",
			["ghost.tests.test_phone_login.record_verified", "ghost.tests.test_phone_login.failing_sender"],
		):
			_, out = self.sign_in()
		self.assertEqual(HOOKED, [(out["user"], PHONE)])

	def test_a_failing_hook_is_logged_without_the_number_or_the_code(self):
		ghost = self.ghost()
		code = self.ask(ghost)
		with hooks_with("ghost_phone_verified", ["ghost.tests.test_phone_login.leaky_hook"]):
			with AsIfInARequest(phone=PHONE, code=code) as request:
				phone_login.verify_and_sign_in(PHONE, code, session_user=ghost)
		frappe.set_user("Administrator")
		logged = request.error_logs()
		self.assertIn("Phone sign-in: hook failed", logged)
		self.assertIn("leaky_hook", logged, "the log still says which hook failed")
		for secret in ("9800000001", code):
			self.assertNotIn(secret, logged)


class TestLostAnswerRetry(SignInCase):
	"""The sign-in worked but its answer never reached the browser. The browser still holds the
	ghost's token, which now belongs to the account, so the retry arrives as that account."""

	def state_of_codes(self):
		return frappe.get_all(
			"OTP", filters={"purpose": "Phone Login"}, fields=["name", "status", "wrong_guesses"], order_by="name"
		)

	def test_a_retry_after_success_gets_tokens_for_the_same_account(self):
		_, out = self.sign_in()
		frappe.set_user(out["user"])
		again = phone_login.verify_and_sign_in("98000 00001", "000000", session_user=out["user"])
		frappe.set_user("Administrator")
		self.assertEqual((again["user"], again["phone"]), (out["user"], PHONE))
		self.assertEqual(again["conversion_mode"], "already_converted")
		self.assertTrue(again["access_token"] and again["refresh_token"])
		self.assertNotEqual(again["access_token"], out["access_token"], "fresh tokens")

	def test_the_retry_checks_and_uses_up_no_code(self):
		_, out = self.sign_in()
		someone = self.ghost()
		self.ask(someone)  # a live code for the same number, in another session
		before = self.state_of_codes()
		frappe.set_user(out["user"])
		phone_login.verify_and_sign_in(PHONE, "", session_user=out["user"])
		frappe.set_user("Administrator")
		self.assertEqual(self.state_of_codes(), before)

	def test_any_other_signed_in_caller_is_still_not_a_guest(self):
		_, mine = self.sign_in()
		_, theirs = self.sign_in("+919800000002")
		for user, phone in ((theirs["user"], PHONE), (mine["user"], "+919800000002"), ("Administrator", PHONE)):
			with self.assertRaises(PhoneLoginError, msg=user) as ctx:
				phone_login.verify_and_sign_in(phone, "000000", session_user=user)
			self.assertEqual(ctx.exception.code, "not_guest")

	def test_no_retry_for_a_disabled_account_staff_or_with_the_switch_off(self):
		_, out = self.sign_in()
		frappe.db.set_value("User", out["user"], "enabled", 0)
		with self.assertRaises(PhoneLoginError):
			phone_login.verify_and_sign_in(PHONE, "", session_user=out["user"])
		frappe.db.set_value("User", out["user"], "enabled", 1)
		frappe.get_doc("User", out["user"]).add_roles("System Manager")
		with self.assertRaises(PhoneLoginError):
			phone_login.verify_and_sign_in(PHONE, "", session_user=out["user"])
		frappe.get_doc("User", out["user"]).remove_roles("System Manager")
		frappe.db.set_single_value("Ghost Settings", "phone_login_mode", "Off")
		with self.assertRaises(PhoneLoginError) as ctx:
			phone_login.verify_and_sign_in(PHONE, "", session_user=out["user"])
		self.assertEqual(ctx.exception.code, "off")

	def test_the_endpoint_answers_the_retry_like_a_sign_in(self):
		from ghost.api import phone as api

		_, out = self.sign_in()
		frappe.local.response = frappe._dict()
		frappe.set_user(out["user"])
		again = api.verify_code(phone=PHONE, code="000000")
		frappe.set_user("Administrator")
		self.assertIsNone(frappe.local.response.get("http_status_code"))
		self.assertEqual((again["user"], again["conversion_mode"]), (out["user"], "already_converted"))


class TestEndpoints(PhoneCase):
	def setUp(self):
		super().setUp()
		frappe.local.response = frappe._dict()
		self._request_ip = getattr(frappe.local, "request_ip", None)
		frappe.local.request_ip = "10.0.0.7"  # the rate-limit decorator reads it
		patcher = mock.patch("ghost.api.phone._ip", return_value="10.0.0.7")
		patcher.start()
		self.addCleanup(patcher.stop)

	def tearDown(self):
		frappe.local.request_ip = self._request_ip
		super().tearDown()

	def test_options_says_on_only_in_public_mode(self):
		from ghost.api import phone as api

		self.assertEqual(api.options(), {"whatsapp": True})
		frappe.db.set_single_value("Ghost Settings", "phone_login_mode", "Test numbers")
		self.assertEqual(api.options(), {"whatsapp": False})
		frappe.db.set_single_value("Ghost Settings", "phone_login_mode", "Off")
		self.assertEqual(api.options(), {"whatsapp": False})
		self.assertIn(api.options, frappe.guest_methods)

	def test_send_then_verify_signs_the_guest_in(self):
		from ghost.api import phone as api

		ghost = self.ghost()
		frappe.set_user(ghost)
		self.assertEqual(api.send_code(phone=PHONE)["sent"], True)
		out = api.verify_code(phone=PHONE, code=SENT[-1]["code"], first_name="Guest", last_name="User")
		self.assertEqual(out["phone"], PHONE)
		self.assertTrue(out["access_token"])

	def test_a_refusal_is_an_http_error_with_a_code_and_the_wait(self):
		from ghost.api import phone as api

		otp_guard.RESEND_COOLDOWN_SECONDS = 30
		ghost = self.ghost()
		frappe.set_user(ghost)
		api.send_code(phone=PHONE)
		frappe.local.response = frappe._dict()
		self.assertIsNone(api.send_code(phone=PHONE))
		r = frappe.local.response
		self.assertEqual((r.http_status_code, r.error_code), (429, "wait"))
		self.assertTrue(r.retry_in > 0)
		self.assertIn("wait", r.message)

	def test_the_endpoints_are_not_open_to_guests(self):
		from ghost.api import phone as api

		self.assertNotIn(api.send_code, frappe.guest_methods)
		self.assertNotIn(api.verify_code, frappe.guest_methods)

	def test_an_unexpected_error_is_a_plain_400_and_its_log_holds_no_number_or_code(self):
		from ghost.api import phone as api

		ghost = self.ghost()
		frappe.set_user(ghost)
		api.send_code(phone=PHONE)
		code = SENT[-1]["code"]
		frappe.local.request_ip = "10.0.7.7"
		boom = frappe.DuplicateEntryError(f"Duplicate entry '{PHONE}' for key 'verified_phone'")
		with mock.patch("ghost.api.ghost.complete_conversion", side_effect=boom):
			with AsIfInARequest(phone="98000 00001", code=code) as request:
				frappe.local.response = frappe._dict()
				self.assertIsNone(api.verify_code(phone="98000 00001", code=code))
				self.assertEqual(frappe.local.form_dict.get("code"), code, "the request's form is put back")
		frappe.set_user("Administrator")
		r = frappe.local.response
		self.assertEqual((r.http_status_code, r.error_code), (400, "send_failed"))
		logged = request.error_logs()
		self.assertIn("Phone sign-in: unexpected error", logged)
		self.assertIn("DuplicateEntryError", logged)
		for secret in ("9800000001", "98000 00001", code):
			self.assertNotIn(secret, logged)

	def test_the_request_form_is_out_of_reach_of_any_log_during_a_step(self):
		from ghost.api import phone as api

		seen = []
		ghost = self.ghost()
		frappe.set_user(ghost)
		with mock.patch.object(
			phone_login, "send_code", side_effect=lambda *a, **k: seen.append(dict(frappe.local.form_dict)) or {}
		):
			with AsIfInARequest(phone=PHONE):
				api.send_code(phone=PHONE)
		self.assertEqual(seen, [{}])

	def test_the_profile_shows_the_proven_number_and_it_cannot_be_changed_or_taken(self):
		from ghost.api import phone as api
		from ghost.api.user_details import get_user_details, update_mobile_number

		for name in frappe.get_all("User", filters={"verified_phone": PHONE}, pluck="name"):
			frappe.delete_doc("User", name, force=True)
		frappe.db.sql("update `tabUser` set mobile_no = NULL where mobile_no like '%%9800000001'")
		ghost = self.ghost()
		frappe.set_user(ghost)
		api.send_code(phone=PHONE)
		out = api.verify_code(phone=PHONE, code=SENT[-1]["code"])
		frappe.set_user(out["user"])
		self.assertEqual(get_user_details()["verified_phone"], PHONE)
		with self.assertRaises(frappe.ValidationError):
			update_mobile_number("+919800000555")
		self.assertEqual(update_mobile_number("098000 00001")["mobile_no"], PHONE, "the same number is fine")
		other = self.ghost()
		frappe.set_user(other)
		for typed in ("+91 98000 00001", "09800000001", "9800000001"):
			with self.assertRaises(frappe.ValidationError, msg=typed):
				update_mobile_number(typed)
